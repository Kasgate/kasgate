import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  atomicCreateExclusiveSecureFile,
  defaultPolicy,
  HEADER_AGENT_BUDGET_KEY,
  initializeServeClient,
  KasGateAgentClient,
  KaspaAgentKey,
  kasToSompi,
  loadOrCreateWallet,
  loadWallet,
  PolicyError,
  resolveEffectivePolicy,
  SERVER_VERSION,
  SpendLedger,
  SpendLedgerError,
  StorageSecurityError,
  validateAgentBudgetKey,
  ValidationError,
} from "../src/index.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-caps-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function make402Response(amountSompi: bigint, network = "kaspa:testnet-10"): Response {
  const recipient = "kaspatest:qp47f29n6w902c7s09l6g5s3v5e3u3g3y0v8u3w6r0t5z2x4c6v8b0n2m4";
  const challenge = {
    x402Version: 2,
    accepts: [
      {
        scheme: "kaspa-exact-v1",
        network,
        amount: amountSompi.toString(),
        asset: "KAS",
        payTo: recipient,
        maxTimeoutSeconds: 60,
        extra: { nonce: "nonce-test-001" },
      },
    ],
  };
  const encoded = Buffer.from(JSON.stringify(challenge), "utf8").toString("base64");
  return new Response(JSON.stringify({ error: "payment_required" }), {
    status: 402,
    headers: {
      "Content-Type": "application/json",
      "PAYMENT-REQUIRED": encoded,
    },
  });
}

describe("MCP local spend caps (KASGATE_MAX_PER_CALL_KAS and KASGATE_DAILY_LIMIT_KAS)", () => {
  it("enforces KASGATE_MAX_PER_CALL_KAS at exact boundary and blocks +1 sompi before signing", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    const ledger = new SpendLedger(ledgerPath);
    const key = KaspaAgentKey.fromHex("11".repeat(32), "testnet-10");
    const policy = resolveEffectivePolicy(defaultPolicy(), {
      KASGATE_MAX_PER_CALL_KAS: "1.5",
      KASGATE_DAILY_LIMIT_KAS: "10",
    });

    const signerSpy = vi.fn(async () => ({
      rail: "x402" as const,
      headers: { "PAYMENT-SIGNATURE": "sig-ok" },
      txid: "aa".repeat(32),
    }));

    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      if (headers.has("PAYMENT-SIGNATURE")) {
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return make402Response(150_000_000n); // exactly 1.5 KAS
    });

    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: fetchMock,
      paymentProvider: signerSpy,
    });

    const okRes = await client.callPaidEndpoint({ slug: "echo-api" });
    expect(okRes.status).toBe(200);
    expect(signerSpy).toHaveBeenCalledTimes(1);

    // Now return 1.5 KAS + 1 sompi (150_000_001n) -> MUST fail closed BEFORE signing
    fetchMock.mockImplementationOnce(async () => make402Response(150_000_001n));
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(PolicyError);
    expect(signerSpy).toHaveBeenCalledTimes(1);
  });

  it("tracks cumulative UTC daily spend, blocks over KASGATE_DAILY_LIMIT_KAS, and rolls over at UTC midnight", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    let fakeNowMs = Date.parse("2026-12-25T23:58:00.000Z");
    const ledger = new SpendLedger(ledgerPath, () => fakeNowMs);
    const key = KaspaAgentKey.fromHex("22".repeat(32), "testnet-10");
    const policy = resolveEffectivePolicy(defaultPolicy(), {
      KASGATE_MAX_PER_CALL_KAS: "3",
      KASGATE_DAILY_LIMIT_KAS: "5",
    });
    expect(policy.dailyCapWindow).toBe("utc_day");

    const signerSpy = vi.fn(async () => ({
      rail: "x402" as const,
      headers: { "PAYMENT-SIGNATURE": "sig-ok" },
      txid: "bb".repeat(32),
    }));

    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      if (headers.has("PAYMENT-SIGNATURE")) {
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return make402Response(300_000_000n); // 3 KAS
    });

    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: fetchMock,
      paymentProvider: signerSpy,
    });

    // Call 1: 3 KAS -> allowed (3 / 5 KAS used today UTC)
    await client.callPaidEndpoint({ slug: "echo-api" });
    expect(signerSpy).toHaveBeenCalledTimes(1);
    expect(ledger.getUsageUtcDay().usedSompi).toBe(300_000_000n);

    // Check file permissions (0600)
    if (process.platform !== "win32") {
      expect(fs.statSync(ledgerPath).mode & 0o777).toBe(0o600);
    }

    // Call 2 (same UTC day, 23:59Z): 3 KAS -> 3 + 3 = 6 > 5 -> blocked before signing
    fakeNowMs = Date.parse("2026-12-25T23:59:00.000Z");
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/daily_limit/);
    expect(signerSpy).toHaveBeenCalledTimes(1);

    // Advance 2 minutes across UTC midnight -> 2026-12-26T00:01:00Z -> UTC daily spend resets to 0
    fakeNowMs = Date.parse("2026-12-26T00:01:00.000Z");
    expect(ledger.getUsageUtcDay().usedSompi).toBe(0n);
    const afterRollover = await client.callPaidEndpoint({ slug: "echo-api" });
    expect(afterRollover.status).toBe(200);
    expect(signerSpy).toHaveBeenCalledTimes(2);
    expect(ledger.getUsageUtcDay().usedSompi).toBe(300_000_000n);
  });

  it("fails closed on invalid KASGATE_MAX_PER_CALL_KAS and KASGATE_DAILY_LIMIT_KAS env values", () => {
    const badValues = ["", "   ", "NaN", "Infinity", "-Infinity", "-1", "0", "0.0", "abc", "1e-5", "0.000000001"];
    for (const bad of badValues) {
      expect(() =>
        resolveEffectivePolicy(defaultPolicy(), { KASGATE_MAX_PER_CALL_KAS: bad }),
      ).toThrow(PolicyError);
      expect(() =>
        resolveEffectivePolicy(defaultPolicy(), { KASGATE_DAILY_LIMIT_KAS: bad }),
      ).toThrow(PolicyError);
    }
    expect(() => kasToSompi(1e-9)).toThrow();
    expect(() => kasToSompi(Number.NaN)).toThrow();
    expect(() => kasToSompi(Number.POSITIVE_INFINITY)).toThrow();
  });

  it("fails closed when spend-ledger.json is corrupted", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    fs.writeFileSync(ledgerPath, "{corrupt json", { mode: 0o600 });
    const ledger = new SpendLedger(ledgerPath);
    expect(() => ledger.getUsageUtcDay()).toThrow(SpendLedgerError);
  });
});

describe("MCP first-run local wallet auto-init and secret safety", () => {
  it("creates ~/.kasgate (0700) and wallet.json (0600), is idempotent, and never leaks private key to stderr", () => {
    const dir = makeTmpDir();
    const kasgateDir = path.join(dir, ".kasgate");
    const walletPath = path.join(kasgateDir, "wallet.json");

    const stderrChunks: string[] = [];
    const first = initializeServeClient({
      walletPath,
      env: { KASGATE_NETWORK: "testnet-10" },
      io: {
        stdout: () => {},
        stderr: (text) => stderrChunks.push(text),
      },
    });

    expect(first.createdWallet).toBe(true);
    expect(first.client.key.address.startsWith("kaspatest:")).toBe(true);

    if (process.platform !== "win32") {
      expect(fs.statSync(kasgateDir).mode & 0o777).toBe(0o700);
      expect(fs.statSync(walletPath).mode & 0o777).toBe(0o600);
    }

    const loaded = loadWallet(walletPath);
    const stderrText = stderrChunks.join("");
    expect(stderrText).toContain(loaded.key.address);
    expect(stderrText).not.toContain(loaded.wallet.privateKeyHex);
    expect(stderrText.toLowerCase()).not.toContain(loaded.wallet.privateKeyHex.toLowerCase());

    // Second run must NOT overwrite the existing wallet
    const stderrChunks2: string[] = [];
    const second = initializeServeClient({
      walletPath,
      env: { KASGATE_NETWORK: "testnet-10" },
      io: {
        stdout: () => {},
        stderr: (text) => stderrChunks2.push(text),
      },
    });
    expect(second.createdWallet).toBe(false);
    expect(second.client.key.address).toBe(first.client.key.address);
    expect(loadWallet(walletPath).wallet.privateKeyHex).toBe(loaded.wallet.privateKeyHex);

    // Exclusive create must never overwrite existing file
    expect(atomicCreateExclusiveSecureFile(walletPath, "should-not-overwrite")).toBe(false);
    expect(loadWallet(walletPath).wallet.privateKeyHex).toBe(loaded.wallet.privateKeyHex);
  });

  it("refuses overly permissive wallet.json mode fail-closed", () => {
    if (process.platform === "win32") return;
    const dir = makeTmpDir();
    const walletPath = path.join(dir, ".kasgate", "wallet.json");
    loadOrCreateWallet({ walletPath, network: "mainnet" });
    fs.chmodSync(walletPath, 0o644);
    expect(() =>
      initializeServeClient({
        walletPath,
        env: {},
        io: { stdout: () => {}, stderr: () => {} },
      }),
    ).toThrow(StorageSecurityError);
  });

  it("does not create wallet.json when KASGATE_PRIVATE_KEY or KASGATE_AGENT_BUDGET_KEY is supplied", () => {
    const dir = makeTmpDir();
    const walletPath1 = path.join(dir, "w1", "wallet.json");
    const res1 = initializeServeClient({
      walletPath: walletPath1,
      env: {
        KASGATE_PRIVATE_KEY: "33".repeat(32),
        KASGATE_NETWORK: "testnet-10",
      },
      io: { stdout: () => {}, stderr: () => {} },
    });
    expect(res1.createdWallet).toBe(false);
    expect(fs.existsSync(walletPath1)).toBe(false);

    const walletPath2 = path.join(dir, "w2", "wallet.json");
    const res2 = initializeServeClient({
      walletPath: walletPath2,
      env: {
        KASGATE_AGENT_BUDGET_KEY: "kgb_test_budget_key_01",
        KASGATE_NETWORK: "testnet-10",
      },
      io: { stdout: () => {}, stderr: () => {} },
    });
    expect(res2.createdWallet).toBe(false);
    expect(fs.existsSync(walletPath2)).toBe(false);
  });
});

describe("MCP scoped agent budget key forwarding (KASGATE_AGENT_BUDGET_KEY)", () => {
  it("forwards X-KasGate-Agent-Key on /p/{slug} calls and omits it on non-/p/ calls", async () => {
    const dir = makeTmpDir();
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const key = KaspaAgentKey.fromHex("44".repeat(32), "testnet-10");
    const policy = resolveEffectivePolicy(defaultPolicy(), {});
    const budgetKey = "kgb_scoped_test_key_999";

    const seenHeaders: Array<{ url: string; agentKey: string | null }> = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      seenHeaders.push({ url, agentKey: headers.get(HEADER_AGENT_BUDGET_KEY) });
      if (url.includes("/v1/directory")) {
        return new Response(JSON.stringify({ endpoints: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      agentBudgetKey: budgetKey,
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: fetchMock,
    });

    await client.listDirectory();
    await client.callPaidEndpoint({ slug: "echo-api" });

    // A free endpoint (HTTP 200 on the unpaid probe) never needs the agent budget key.
    expect(seenHeaders).toEqual([
      { url: "https://gw-testnet.kasgate.app/v1/directory", agentKey: null },
      { url: "https://gw-testnet.kasgate.app/p/echo-api", agentKey: null },
    ]);
  });

  it("rejects malformed or CRLF-injected KASGATE_AGENT_BUDGET_KEY without echoing the secret", () => {
    const secretBad = "kgb_secret_leak_check\r\nX-Injected: evil";
    expect(() => validateAgentBudgetKey(secretBad)).toThrow(ValidationError);
    try {
      validateAgentBudgetKey(secretBad);
    } catch (err) {
      expect(String(err)).not.toContain("secret_leak_check");
    }

    for (const bad of ["", "   ", "kgb_", "not_kgb_123", "kgb_has space", "kgb_bad\nheader", 123 as unknown]) {
      expect(() => validateAgentBudgetKey(bad)).toThrow(ValidationError);
    }
  });

  it("reflects patch version bump to 0.1.6", () => {
    expect(SERVER_VERSION).toBe("0.1.6");
  });
});
