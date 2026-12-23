import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  compilePolicy,
  createWallet,
  KasGateAgentClient,
  McpStdioServer,
  parseMppChallengeHeader,
  PaymentRejectedError,
  PolicyError,
  ProtocolError,
  readSecureFile,
  scriptPublicKeyForAddress,
  SpendLedger,
  StorageSecurityError,
  validateGatewayUrl,
  validateSubpath,
  ValidationError,
} from "../src/index.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-rt-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("Red-Team QA Regression Suite (HIGH-1 through LOW-9)", () => {
  it("HIGH-1a: builds, Schnorr-signs, and broadcasts a real Kaspa L1 tx for mpp-charge with kasgate:v1:<memo> payload", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const merchantKey = createWallet({ walletPath: path.join(dir, "m.json"), network: "testnet-10" }).key;
    const feeKey = createWallet({ walletPath: path.join(dir, "f.json"), network: "testnet-10" }).key;

    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const payerSpk = scriptPublicKeyForAddress(key.address);

    const memo = "d250bcd1c4d072a0889648527d6fd4d5";
    const chargeReq = {
      amount: "60000000",
      currency: "KAS",
      recipient: merchantKey.address,
      methodDetails: {
        network: "kaspa:testnet-10",
        merchantAddress: merchantKey.address,
        merchantAmountSompi: "40000000",
        feeAddress: feeKey.address,
        feeAmountSompi: "20000000",
        memo,
      },
    };
    const wwwAuth =
      `Payment id="ch_l1_1", realm="gw-testnet.kasgate.app", method="kaspa", intent="charge", ` +
      `expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(chargeReq)).toString("base64url")}"`;

    let broadcastedTx: Record<string, unknown> | null = null;
    const broadcastedTxId = "b".repeat(64);
    let submittedAuth: string | null = null;

    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      expect(init?.redirect).toBe("error");
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              address: key.address,
              outpoint: { transactionId: "1".repeat(64), index: 0 },
              utxoEntry: {
                amount: "200000000",
                scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex },
              },
            },
          ]),
          { status: 200 },
        );
      }
      if (url.endsWith("/transactions") && init?.method === "POST") {
        broadcastedTx = JSON.parse(String(init.body)) as Record<string, unknown>;
        return new Response(JSON.stringify({ transactionId: broadcastedTxId }), { status: 200 });
      }
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (!hdrs.Authorization) {
        return new Response(JSON.stringify({ error: "payment_required" }), {
          status: 402,
          headers: { "WWW-Authenticate": wwwAuth },
        });
      }
      submittedAuth = hdrs.Authorization;
      const receiptB64 = Buffer.from(
        JSON.stringify({ status: "success", method: "kaspa", intent: "charge", reference: broadcastedTxId }),
      ).toString("base64url");
      return new Response(JSON.stringify({ blockCount: 12345 }), {
        status: 200,
        headers: { "Payment-Receipt": receiptB64 },
      });
    });

    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    const res = await client.callPaidEndpoint({ slug: "gatekeeper", subpath: "l1/network" });

    expect(res.status).toBe(200);
    expect(res.payment?.rail).toBe("mpp-charge");
    expect(res.payment?.txid).toBe(broadcastedTxId);
    expect(broadcastedTx).not.toBeNull();

    const tx = (broadcastedTx as unknown as { transaction: { inputs: Array<{ signatureScript: string }>; outputs: Array<{ amount: number }>; payload: string } }).transaction;
    expect(tx.inputs[0]?.signatureScript).toMatch(/^41[0-9a-f]{128}01$/);
    expect(tx.payload).toBe(Buffer.from(`kasgate:v1:${memo}`, "utf8").toString("hex"));
    expect(tx.outputs[0]?.amount).toBe(40_000_000);
    expect(tx.outputs[1]?.amount).toBe(20_000_000);
    expect(tx.outputs.length).toBe(3); // merchant + fee + change

    // Ledger recorded exact total including L1 miner fee (> 60_000_000 sompi)
    expect(ledger.getUsage24h().usedSompi).toBeGreaterThan(60_000_000n);
    expect(submittedAuth).not.toBeNull();
  });

  it("HIGH-1b: rolls back spend ledger reservation and returns isError: true in MCP when gateway rejects with 402", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));

    const sessionReq = {
      amount: "60000000",
      currency: "KAS",
      recipient: key.address,
      methodDetails: {
        network: "kaspa:testnet-10",
        sessionType: "prepaid",
        nonce: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      },
    };
    const wwwAuth =
      `Payment id="ch_sess_fail", realm="gw-testnet.kasgate.app", method="kaspa", intent="session", ` +
      `expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(sessionReq)).toString("base64url")}"`;

    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/v1/prepaid/challenge")) {
        const reqBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, string>;
        return new Response(
          JSON.stringify({
            nonce: "nonce_reject_test_1234567890abcd",
            message: "KasGate\nPurpose: prepaid-debit",
            slug: reqBody.slug,
            payer_address: reqBody.payer_address,
            method: reqBody.method,
            path: reqBody.path,
            body_hash: reqBody.body_hash,
            amount_sompi: "60000000",
          }),
          { status: 201 },
        );
      }
      // Both initial probe and paid retry return 402 rejection
      return new Response(JSON.stringify({ error: "insufficient_balance" }), {
        status: 402,
        headers: { "WWW-Authenticate": wwwAuth },
      });
    });

    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    const server = new McpStdioServer(client);

    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PaymentRejectedError);
    // Reservation MUST have been rolled back!
    expect(ledger.getUsage24h().usedSompi).toBe(0n);
    expect(ledger.getUsage24h().txCount).toBe(0);

    // Via MCP tools/call, must return isError: true
    const mcpResp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 7,
      method: "tools/call",
      params: { name: "call_paid_endpoint", arguments: { slug: "kas-price" } },
    });
    expect((mcpResp?.result as { isError?: boolean })?.isError).toBe(true);
    expect(ledger.getUsage24h().usedSompi).toBe(0n);
  });

  it("HIGH-2: serializes concurrent callPaidEndpoint calls so 24h daily cap cannot be bypassed via TOCTOU race", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "mainnet" });
    const policy = compilePolicy({
      maxPerPaymentKas: "2",
      dailyCapKas: "2",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));

    const sessionReq = {
      amount: "100000000", // 1 KAS
      currency: "KAS",
      recipient: key.address,
      methodDetails: { network: "kaspa:mainnet", sessionType: "prepaid", nonce: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" },
    };
    const wwwAuth =
      `Payment id="ch_race", realm="gw.kasgate.app", method="kaspa", intent="session", ` +
      `expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(sessionReq)).toString("base64url")}"`;

    const mockFetch = vi.fn(async (_url: string, init?: RequestInit) => {
      // Small async delay to force overlap if locking were broken
      await new Promise((r) => setTimeout(r, 15));
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (!hdrs.Authorization) {
        return new Response("", { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      fetch: mockFetch,
      paymentProvider: async () => ({
        rail: "mpp-session",
        headers: { Authorization: "Payment dummy" },
        reference: "ref-race",
      }),
    });

    // Fire 5 concurrent calls of 1 KAS each against a 2 KAS daily cap
    const outcomes = await Promise.allSettled([
      client.callPaidEndpoint({ slug: "kas-price" }),
      client.callPaidEndpoint({ slug: "kas-price" }),
      client.callPaidEndpoint({ slug: "kas-price" }),
      client.callPaidEndpoint({ slug: "kas-price" }),
      client.callPaidEndpoint({ slug: "kas-price" }),
    ]);

    const succeeded = outcomes.filter((o) => o.status === "fulfilled");
    const rejected = outcomes.filter((o) => o.status === "rejected");
    expect(succeeded).toHaveLength(2);
    expect(rejected).toHaveLength(3);
    expect(ledger.getUsage24h().usedSompi).toBe(200_000_000n);
    expect(ledger.getUsage24h().txCount).toBe(2);
  });

  it("HIGH-3: blocks rail-price mismatch, invalid merchant+fee > amount, and L1 miner fee pushing total over cap", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const merchantKey = createWallet({ walletPath: path.join(dir, "m2.json"), network: "testnet-10" }).key;
    const feeKey = createWallet({ walletPath: path.join(dir, "f2.json"), network: "testnet-10" }).key;

    // 1. amount < merchantAmountSompi + feeAmountSompi must fail closed in parseMppChallengeHeader
    const badReq = {
      amount: "50000000",
      currency: "KAS",
      recipient: merchantKey.address,
      methodDetails: {
        network: "kaspa:testnet-10",
        merchantAddress: merchantKey.address,
        merchantAmountSompi: "40000000",
        feeAddress: feeKey.address,
        feeAmountSompi: "20000000",
        memo: "bad",
      },
    };
    const badHeader = `Payment id="ch_bad", realm="gw-testnet.kasgate.app", method="kaspa", intent="charge", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(badReq)).toString("base64url")}"`;
    expect(() => parseMppChallengeHeader(badHeader)).toThrow(ProtocolError);

    // 2. Rail-price mismatch: mpp-charge is 1 KAS (under 5 KAS cap) but chosen mpp-session is 6 KAS (over cap)
    const chargeReq = {
      amount: "100000000",
      currency: "KAS",
      recipient: merchantKey.address,
      methodDetails: {
        network: "kaspa:testnet-10",
        merchantAddress: merchantKey.address,
        merchantAmountSompi: "100000000",
        feeAmountSompi: "0",
        memo: "m1",
      },
    };
    const expensiveSessionReq = {
      amount: "600000000",
      currency: "KAS",
      recipient: merchantKey.address,
      methodDetails: { network: "kaspa:testnet-10", sessionType: "prepaid", nonce: "cccccccccccccccccccccccccccccccc" },
    };
    const mismatchWwwAuth =
      `Payment id="ch_c", realm="gw-testnet.kasgate.app", method="kaspa", intent="charge", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(chargeReq)).toString("base64url")}", ` +
      `Payment id="ch_s", realm="gw-testnet.kasgate.app", method="kaspa", intent="session", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(expensiveSessionReq)).toString("base64url")}"`;

    const signerSpy = vi.fn();
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const mismatchClient = new KasGateAgentClient({
      key,
      policy,
      ledger,
      fetch: async () => new Response("", { status: 402, headers: { "WWW-Authenticate": mismatchWwwAuth } }),
      paymentProvider: signerSpy,
    });
    await expect(mismatchClient.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PolicyError);
    expect(signerSpy).not.toHaveBeenCalled();

    // 3. L1 miner fee pushes total over exact 1 KAS cap -> blocked BEFORE broadcast!
    const exactCapPolicy = compilePolicy({
      maxPerPaymentKas: "1",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const exact1KasCharge = `Payment id="ch_1kas", realm="gw-testnet.kasgate.app", method="kaspa", intent="charge", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(chargeReq)).toString("base64url")}"`;
    const payerSpk = scriptPublicKeyForAddress(key.address);
    const broadcastSpy = vi.fn();
    const feeOverCapClient = new KasGateAgentClient({
      key,
      policy: exactCapPolicy,
      ledger,
      fetch: async (url: string, init?: RequestInit) => {
        if (url.includes("/utxos")) {
          return new Response(
            JSON.stringify([
              {
                address: key.address,
                outpoint: { transactionId: "2".repeat(64), index: 0 },
                utxoEntry: { amount: "200000000", scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex } },
              },
            ]),
            { status: 200 },
          );
        }
        if (url.endsWith("/transactions")) {
          broadcastSpy();
          return new Response(JSON.stringify({ transactionId: "c".repeat(64) }), { status: 200 });
        }
        return new Response("", { status: 402, headers: { "WWW-Authenticate": exact1KasCharge } });
      },
    });
    await expect(feeOverCapClient.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PolicyError);
    expect(broadcastSpy).not.toHaveBeenCalled();
  });

  it("HIGH-4: runs CLI properly when invoked via a symlink (npx / node_modules/.bin/kasgate-mcp)", () => {
    const dir = makeTmpDir();
    const distCli = path.resolve(process.cwd(), "dist/cli.js");
    const symlinkPath = path.join(dir, "kasgate-mcp");
    fs.symlinkSync(distCli, symlinkPath);

    const out = execFileSync(process.execPath, [symlinkPath, "--help"], { encoding: "utf8" });
    expect(out).toContain("@kasgate/mcp-server");
    expect(out).toContain("Usage:");
  });

  it("MEDIUM-5: rejects HTTP 302/307 redirects fail-closed on gateway fetch", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "mainnet" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      fetch: async (_url, init) => {
        expect(init?.redirect).toBe("error");
        return new Response(null, { status: 302, headers: { Location: "https://evil.example.com" } });
      },
    });

    await expect(client.quoteEndpoint({ slug: "kas-price" })).rejects.toThrow(ProtocolError);
    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(ProtocolError);
  });

  it("MEDIUM-6: rejects plaintext http:// for non-localhost URLs and allows localhost / 127.0.0.1 / [::1]", () => {
    expect(() => validateGatewayUrl("http://evil.example.com")).toThrow(ValidationError);
    expect(() => validateGatewayUrl("http://gw.kasgate.app")).toThrow(ValidationError);
    expect(validateGatewayUrl("https://gw.kasgate.app/")).toBe("https://gw.kasgate.app");
    expect(validateGatewayUrl("http://localhost:8000")).toBe("http://localhost:8000");
    expect(validateGatewayUrl("http://127.0.0.1:8000")).toBe("http://127.0.0.1:8000");
    expect(validateGatewayUrl("http://[::1]:8000")).toBe("http://[::1]:8000");
  });

  it("LOW-7 & LOW-9: rejects symlinks in readSecureFile (O_NOFOLLOW) and rejects leading // in validateSubpath", () => {
    const dir = makeTmpDir();
    const target = path.join(dir, "real-wallet.json");
    const link = path.join(dir, "link-wallet.json");
    fs.writeFileSync(target, "{}", { mode: 0o600 });
    fs.symlinkSync(target, link);

    if (process.platform !== "win32") {
      expect(() => readSecureFile(link)).toThrow(StorageSecurityError);
    }

    expect(() => validateSubpath("//evil.example/path")).toThrow(ValidationError);
    expect(() => validateSubpath("///leading")).toThrow(ValidationError);
    expect(validateSubpath("/l1/network")).toBe("l1/network");
  });
});
