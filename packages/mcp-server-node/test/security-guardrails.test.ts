import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { inspect } from "node:util";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildEndpointUrl,
  compilePolicy,
  createWallet,
  evaluatePolicy,
  KasGateAgentClient,
  KaspaAgentKey,
  loadWallet,
  PolicyError,
  redactSecrets,
  resolveEffectivePolicy,
  runCli,
  sanitizeRequestHeaders,
  SpendLedger,
  SpendLedgerError,
  StorageSecurityError,
  validateSlug,
  validateSubpath,
  ValidationError,
} from "../src/index.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-sec-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function makeMpp402Response(amountSompi: string, network = "kaspa:mainnet"): Response {
  const reqObj = {
    amount: amountSompi,
    currency: "KAS",
    recipient: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
    methodDetails: {
      network,
      sessionType: "prepaid",
      nonce: "0123456789abcdef0123456789abcdef",
      depositUrl: "https://gw.kasgate.app/v1/prepaid/deposits",
    },
  };
  const requestB64 = Buffer.from(JSON.stringify(reqObj), "utf8").toString("base64url");
  const wwwAuth =
    `Payment id="ch_test_1", realm="gw.kasgate.app", method="kaspa", intent="session", ` +
    `expires="2027-01-01T00:00:00Z", request="${requestB64}"`;
  return new Response(JSON.stringify({ error: "payment_required" }), {
    status: 402,
    headers: { "WWW-Authenticate": wwwAuth, "Content-Type": "application/json" },
  });
}

describe("Agent Wallet Fail-Closed Security Guardrails", () => {
  it("enforces per-payment cap at exact sompi boundary and blocks +1 sompi BEFORE signing", async () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    const ledgerPath = path.join(dir, "spend-ledger.json");
    const { key } = createWallet({
      walletPath,
      network: "mainnet",
      policy: { maxPerPaymentKas: "5", dailyCapKas: "25" },
    });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(ledgerPath);

    // Exact boundary: 5 KAS = 500_000_000 sompi -> allowed
    const exactEval = evaluatePolicy({
      slug: "kas-price",
      amountSompi: 500_000_000n,
      policy,
      dailyUsedSompi: 0n,
    });
    expect(exactEval.allowed).toBe(true);
    expect(exactEval.withinPerPaymentCap).toBe(true);

    // +1 sompi: 500_000_001 sompi -> blocked BEFORE paymentProvider is ever called
    const signerSpy = vi.fn();
    const mockFetch = vi.fn(async () => makeMpp402Response("500000001"));
    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      fetch: mockFetch,
      paymentProvider: signerSpy,
    });

    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PolicyError);
    expect(signerSpy).not.toHaveBeenCalled();
    expect(ledger.getUsage24h().usedSompi).toBe(0n);
  });

  it("fails closed on invalid, zero, negative, NaN, or Infinity caps", () => {
    const badValues = ["0", "-1", "NaN", "Infinity", "abc", "1.123456789", ""];
    for (const bad of badValues) {
      expect(() =>
        compilePolicy({
          maxPerPaymentKas: bad,
          dailyCapKas: "25",
          allowlistMode: "open",
          allowedSlugs: [],
        }),
      ).toThrow(PolicyError);
      expect(() =>
        compilePolicy({
          maxPerPaymentKas: "5",
          dailyCapKas: bad,
          allowlistMode: "open",
          allowedSlugs: [],
        }),
      ).toThrow(PolicyError);
    }

    expect(() =>
      resolveEffectivePolicy(
        { maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] },
        { KASGATE_MAX_PER_PAYMENT_KAS: "-0.5" },
      ),
    ).toThrow(PolicyError);
  });

  it("persists rolling 24h daily spend across fresh SpendLedger restarts and expires after 24h", () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    let nowMs = 1_700_000_000_000;

    // Session 1: spend 20 KAS out of 25 KAS daily cap
    const ledger1 = new SpendLedger(ledgerPath, () => nowMs);
    ledger1.recordSpend({ slug: "kas-price", amountSompi: 2_000_000_000n, rail: "mpp-session" });

    // Verify 0600 permissions on ledger file (POSIX)
    if (process.platform !== "win32") {
      const mode = fs.statSync(ledgerPath).mode & 0o777;
      expect(mode).toBe(0o600);
    }

    // Session 2 (simulated process restart): fresh SpendLedger instance MUST remember 20 KAS spent
    const ledger2 = new SpendLedger(ledgerPath, () => nowMs + 60_000);
    expect(ledger2.getUsage24h().usedSompi).toBe(2_000_000_000n);
    expect(ledger2.getUsage24h().txCount).toBe(1);

    const policy = compilePolicy({
      maxPerPaymentKas: "10",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });

    // Attempting 6 KAS (total 26 KAS > 25 KAS) MUST be blocked
    const blocked = evaluatePolicy({
      slug: "kas-price",
      amountSompi: 600_000_000n,
      policy,
      dailyUsedSompi: ledger2.getUsage24h().usedSompi,
    });
    expect(blocked.allowed).toBe(false);
    expect(blocked.withinDailyCap).toBe(false);

    // Attempting 5 KAS (total 25 KAS == 25 KAS) passes
    const allowed = evaluatePolicy({
      slug: "kas-price",
      amountSompi: 500_000_000n,
      policy,
      dailyUsedSompi: ledger2.getUsage24h().usedSompi,
    });
    expect(allowed.allowed).toBe(true);

    // Advance past 24h window -> old entry expires
    const ledger3 = new SpendLedger(ledgerPath, () => nowMs + 24 * 60 * 60 * 1000 + 1);
    expect(ledger3.getUsage24h().usedSompi).toBe(0n);
    expect(ledger3.getUsage24h().txCount).toBe(0);
  });

  it("fails closed when spend ledger is corrupted or has insecure permissions", () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");

    fs.writeFileSync(ledgerPath, "{corrupted-json", { mode: 0o600 });
    const ledger = new SpendLedger(ledgerPath);
    expect(() => ledger.getUsage24h()).toThrow(SpendLedgerError);

    fs.writeFileSync(ledgerPath, JSON.stringify({ version: 1, entries: [] }), { mode: 0o644 });
    if (process.platform !== "win32") {
      fs.chmodSync(ledgerPath, 0o644);
      expect(() => ledger.getUsage24h()).toThrow(StorageSecurityError);
    }
  });

  it("enforces seller allowlist BEFORE making any network request", async () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    const ledgerPath = path.join(dir, "spend-ledger.json");
    const { key } = createWallet({ walletPath, network: "mainnet" });
    const ledger = new SpendLedger(ledgerPath);

    const fetchSpy = vi.fn(async () => makeMpp402Response("100000000"));
    const allowlistPolicy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: ["kas-price", "gatekeeper"],
    });
    const client = new KasGateAgentClient({
      key,
      policy: allowlistPolicy,
      ledger,
      fetch: fetchSpy,
    });

    await expect(client.callPaidEndpoint({ slug: "untrusted-seller" })).rejects.toThrow(PolicyError);
    expect(fetchSpy).not.toHaveBeenCalled();

    // Strict mode with empty allowlist blocks every slug
    const strictEmpty = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "strict",
      allowedSlugs: [],
    });
    const strictClient = new KasGateAgentClient({
      key,
      policy: strictEmpty,
      ledger,
      fetch: fetchSpy,
    });
    await expect(strictClient.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PolicyError);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects SSRF, path traversal, query smuggling, scheme injection, and forbidden header overrides", () => {
    const badSlugs = [
      "../admin",
      "a/b",
      "http://evil.com",
      "slug?x=1",
      "slug#frag",
      "%2e%2e",
      "UPPERCASE",
      "-leading-dash",
      "slug\r\nX-Injected: 1",
      "",
    ];
    for (const s of badSlugs) {
      expect(() => validateSlug(s)).toThrow(ValidationError);
    }

    const badSubpaths = [
      "../secret",
      "l1/../../etc/passwd",
      "l1/%2e%2e/admin",
      "http://169.254.169.254/latest/meta-data",
      "l1/network?admin=true",
      "l1/network#frag",
      "l1//double",
      "l1\\backslash",
      "l1/bad\x00byte",
    ];
    for (const sub of badSubpaths) {
      expect(() => validateSubpath(sub)).toThrow(ValidationError);
    }

    // Valid slug + subpath works
    expect(buildEndpointUrl("https://gw.kasgate.app", "gatekeeper", "l1/network")).toBe(
      "https://gw.kasgate.app/p/gatekeeper/l1/network",
    );

    // Forbidden header overrides are rejected
    expect(() => sanitizeRequestHeaders({ Authorization: "Bearer spoof" })).toThrow(ValidationError);
    expect(() => sanitizeRequestHeaders({ "PAYMENT-SIGNATURE": "spoof" })).toThrow(ValidationError);
    expect(() => sanitizeRequestHeaders({ Host: "evil.example" })).toThrow(ValidationError);
    expect(() => sanitizeRequestHeaders({ "X-Custom": "ok\r\nEvil: 1" })).toThrow(ValidationError);
  });

  it("creates wallet files with 0600 permissions and refuses insecure 0644/0640 wallet files", () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    createWallet({ walletPath, network: "testnet-10" });

    if (process.platform !== "win32") {
      const mode = fs.statSync(walletPath).mode & 0o777;
      expect(mode).toBe(0o600);

      fs.chmodSync(walletPath, 0o644);
      expect(() => loadWallet(walletPath)).toThrow(StorageSecurityError);

      fs.chmodSync(walletPath, 0o640);
      expect(() => loadWallet(walletPath)).toThrow(StorageSecurityError);

      fs.chmodSync(walletPath, 0o600);
      const reloaded = loadWallet(walletPath);
      expect(reloaded.key.address.startsWith("kaspatest:q")).toBe(true);
    }
  });

  it("never leaks private key in wallet_status, CLI init/policy output, JSON.stringify, inspect, or errors", async () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    const secretHex = "11".repeat(32);
    createWallet({ walletPath, network: "testnet-10", privateKeyHex: secretHex });

    const key = KaspaAgentKey.fromHex(secretHex, "testnet-10");
    expect(JSON.stringify(key)).not.toContain(secretHex);
    expect(inspect(key)).not.toContain(secretHex);
    expect(redactSecrets(`Error with key ${secretHex.toUpperCase()} leaked`, key.redactionTokens())).not.toContain(
      secretHex,
    );

    let stdout = "";
    let stderr = "";
    const io = {
      stdout: (t: string) => {
        stdout += t;
      },
      stderr: (t: string) => {
        stderr += t;
      },
    };

    const code1 = await runCli(["init", "--wallet", walletPath, "--non-interactive"], {}, io);
    expect(code1).toBe(0);
    const code2 = await runCli(["policy", "show", "--wallet", walletPath], {}, io);
    expect(code2).toBe(0);

    expect(stdout.toLowerCase()).not.toContain(secretHex);
    expect(stderr.toLowerCase()).not.toContain(secretHex);
    expect(stdout).toContain(key.address);
    expect(stdout).toContain("Claude Desktop");
    expect(stdout).toContain("Cursor");
    expect(stdout).toContain("ChatGPT");
  });
});
