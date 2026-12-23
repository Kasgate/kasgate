import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  compilePolicy,
  computeKaspaComputeMass,
  createWallet,
  feerateFromEstimate,
  KasGateAgentClient,
  loadWallet,
  McpStdioServer,
  PaymentRejectedError,
  runCli,
  scriptPublicKeyForAddress,
  SpendLedger,
} from "../src/index.js";

const tmpDirs: string[] = [];
function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-r3-"));
  tmpDirs.push(dir);
  return dir;
}
afterEach(() => {
  while (tmpDirs.length > 0) fs.rmSync(tmpDirs.pop()!, { recursive: true, force: true });
});

const p2pk = (b: string) => ({ scriptVersion: 0, scriptHex: "20" + b.repeat(64) + "ac" });

function chargeChallenge(merchant: string, fee: string, network = "kaspa:testnet-10"): string {
  const req = {
    amount: "60000000",
    currency: "KAS",
    recipient: merchant,
    methodDetails: {
      network,
      merchantAddress: merchant,
      merchantAmountSompi: "40000000",
      feeAddress: fee,
      feeAmountSompi: "20000000",
      memo: "d250bcd1c4d072a0889648527d6fd4d5",
    },
  };
  return (
    `Payment id="ch_r3", realm="gw-testnet.kasgate.app", method="kaspa", intent="charge", ` +
    `expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(req)).toString("base64url")}"`
  );
}

function setupL1(dir: string) {
  const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
  const merchant = createWallet({ walletPath: path.join(dir, "m.json"), network: "testnet-10" }).key.address;
  const fee = createWallet({ walletPath: path.join(dir, "f.json"), network: "testnet-10" }).key.address;
  const policy = compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] });
  const ledgerPath = path.join(dir, "spend-ledger.json");
  const ledger = new SpendLedger(ledgerPath);
  return { key, merchant, fee, policy, ledger, ledgerPath };
}

describe("Round 3 regressions", () => {
  it("HIGH: compute mass for 1 input, 3 P2PK outputs and kasgate:v1:<memo> payload is 2491 and fee is mass * feerate", () => {
    const payloadLen = Buffer.from("kasgate:v1:d250bcd1c4d072a0889648527d6fd4d5", "utf8").length;
    expect(payloadLen).toBe(43);
    const mass = computeKaspaComputeMass([{ sigOpCount: 1 }], [p2pk("1"), p2pk("2"), p2pk("3")], payloadLen);
    expect(mass).toBe(2491n);
    expect(mass).toBeGreaterThanOrEqual(2000n);
    expect(mass * 100n).toBe(249100n);
  });

  it("HIGH: feerateFromEstimate uses live normal/priority feerate with network floors", () => {
    const live = {
      priorityBucket: { feerate: 167 },
      normalBuckets: [{ feerate: 138 }, { feerate: 121 }],
      lowBuckets: [{ feerate: 109 }],
    };
    expect(feerateFromEstimate(live, "testnet-10")).toBe(167n);
    expect(feerateFromEstimate({ normalBuckets: [{ feerate: 3 }], priorityBucket: { feerate: 2 } }, "testnet-10")).toBe(100n);
    expect(feerateFromEstimate(null, "testnet-10")).toBe(100n);
    expect(feerateFromEstimate({}, "mainnet")).toBe(1n);
    expect(feerateFromEstimate({ priorityBucket: { feerate: 4.2 } }, "mainnet")).toBe(5n);
  });

  it("HIGH: live TN10 style L1 payment prices miner fee from compute mass x live feerate and records it", async () => {
    const dir = makeTmpDir();
    const { key, merchant, fee, policy, ledger } = setupL1(dir);
    const payerSpk = scriptPublicKeyForAddress(key.address);
    const wwwAuth = chargeChallenge(merchant, fee);
    let broadcast: { transaction: { inputs: unknown[]; outputs: Array<{ amount: number }>; payload: string } } | null = null;
    let feeEstimateCalls = 0;
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/info/fee-estimate")) {
        feeEstimateCalls += 1;
        expect(init?.redirect).toBe("error");
        return new Response(
          JSON.stringify({ priorityBucket: { feerate: 167 }, normalBuckets: [{ feerate: 138 }], lowBuckets: [] }),
          { status: 200 },
        );
      }
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "1".repeat(64), index: 0 },
              utxoEntry: { amount: "500000000", scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex } },
            },
          ]),
          { status: 200 },
        );
      }
      if (url.endsWith("/transactions") && init?.method === "POST") {
        broadcast = JSON.parse(String(init.body));
        return new Response(JSON.stringify({ transactionId: "b".repeat(64) }), { status: 200 });
      }
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (!hdrs.Authorization) return new Response("{}", { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    const res = await client.callPaidEndpoint({ slug: "gatekeeper", subpath: "l1/network" });
    expect(res.status).toBe(200);
    expect(feeEstimateCalls).toBeGreaterThan(0);
    const tx = broadcast!.transaction;
    expect(tx.inputs).toHaveLength(1);
    expect(tx.outputs).toHaveLength(3);
    const inputSum = 500000000n;
    const outSum = tx.outputs.reduce((s, o) => s + BigInt(o.amount), 0n);
    const minerFee = inputSum - outSum;
    const mass = computeKaspaComputeMass([{ sigOpCount: 1 }], [p2pk("1"), p2pk("2"), p2pk("3")], tx.payload.length / 2);
    expect(mass).toBe(2491n);
    expect(minerFee).toBe(mass * 167n);
    expect(minerFee).toBeGreaterThanOrEqual(249100n);
    expect(ledger.getUsage24h().usedSompi).toBe(60000000n + minerFee);
  });

  it("HIGH: falls back to the testnet-10 floor of 100 sompi/gram when /info/fee-estimate is unavailable", async () => {
    const dir = makeTmpDir();
    const { key, merchant, fee, policy, ledger } = setupL1(dir);
    const payerSpk = scriptPublicKeyForAddress(key.address);
    const wwwAuth = chargeChallenge(merchant, fee);
    let broadcast: { transaction: { outputs: Array<{ amount: number }> } } | null = null;
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/info/fee-estimate")) return new Response("nope", { status: 503 });
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "1".repeat(64), index: 0 },
              utxoEntry: { amount: "500000000", scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex } },
            },
          ]),
          { status: 200 },
        );
      }
      if (url.endsWith("/transactions") && init?.method === "POST") {
        broadcast = JSON.parse(String(init.body));
        return new Response(JSON.stringify({ transactionId: "b".repeat(64) }), { status: 200 });
      }
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (!hdrs.Authorization) return new Response("{}", { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
      return new Response("{}", { status: 200 });
    });
    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    await client.callPaidEndpoint({ slug: "gatekeeper" });
    const outSum = broadcast!.transaction.outputs.reduce((s, o) => s + BigInt(o.amount), 0n);
    expect(500000000n - outSum).toBe(249100n);
  });

  it("HIGH: cap check uses the compute-mass fee before signing or broadcasting", async () => {
    const dir = makeTmpDir();
    const { key, merchant, fee, ledger } = setupL1(dir);
    // 0.61 KAS cap: 60,000,000 quoted + 249,100 fee = 60,249,100 > 61,000,000? no, under. Use 0.602 KAS.
    const policy = compilePolicy({ maxPerPaymentKas: "0.602", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] });
    const payerSpk = scriptPublicKeyForAddress(key.address);
    const wwwAuth = chargeChallenge(merchant, fee);
    const broadcastSpy = vi.fn();
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/info/fee-estimate")) return new Response("{}", { status: 500 });
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "1".repeat(64), index: 0 },
              utxoEntry: { amount: "500000000", scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex } },
            },
          ]),
          { status: 200 },
        );
      }
      if (url.endsWith("/transactions")) {
        broadcastSpy();
        return new Response("{}", { status: 200 });
      }
      return new Response("{}", { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
    });
    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    await expect(client.callPaidEndpoint({ slug: "gatekeeper" })).rejects.toThrow();
    expect(broadcastSpy).not.toHaveBeenCalled();
    expect(ledger.getUsage24h().usedSompi).toBe(0n);
  });

  it("MEDIUM: L1 reservation is written before broadcast, and a gateway 402 after broadcast keeps the L1 spend (isError true)", async () => {
    const dir = makeTmpDir();
    const { key, merchant, fee, policy, ledger, ledgerPath } = setupL1(dir);
    const payerSpk = scriptPublicKeyForAddress(key.address);
    const wwwAuth = chargeChallenge(merchant, fee);
    let ledgerAtBroadcast: bigint | null = null;
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/info/fee-estimate")) return new Response("{}", { status: 500 });
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "1".repeat(64), index: 0 },
              utxoEntry: { amount: "500000000", scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex } },
            },
          ]),
          { status: 200 },
        );
      }
      if (url.endsWith("/transactions") && init?.method === "POST") {
        ledgerAtBroadcast = new SpendLedger(ledgerPath).getUsage24h().usedSompi;
        return new Response(JSON.stringify({ transactionId: "b".repeat(64) }), { status: 200 });
      }
      // Gateway rejects the paid retry with 402
      return new Response(JSON.stringify({ error: "underpaid" }), { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
    });
    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    const server = new McpStdioServer(client);
    const resp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: { name: "call_paid_endpoint", arguments: { slug: "gatekeeper" } },
    });
    expect((resp?.result as { isError?: boolean }).isError).toBe(true);
    expect(ledgerAtBroadcast).not.toBeNull();
    expect(ledgerAtBroadcast!).toBe(60000000n + 249100n);
    expect(new SpendLedger(ledgerPath).getUsage24h().usedSompi).toBe(60000000n + 249100n);
    expect(ledger.getUsage24h().txCount).toBe(1);
  });

  it("MEDIUM: L1 broadcast rejected by the node releases the pre-broadcast reservation", async () => {
    const dir = makeTmpDir();
    const { key, merchant, fee, policy, ledger } = setupL1(dir);
    const payerSpk = scriptPublicKeyForAddress(key.address);
    const wwwAuth = chargeChallenge(merchant, fee);
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/info/fee-estimate")) return new Response("{}", { status: 500 });
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "1".repeat(64), index: 0 },
              utxoEntry: { amount: "500000000", scriptPublicKey: { version: 0, scriptPublicKey: payerSpk.scriptHex } },
            },
          ]),
          { status: 200 },
        );
      }
      if (url.endsWith("/transactions") && init?.method === "POST") {
        return new Response(JSON.stringify({ error: "rejected" }), { status: 400 });
      }
      return new Response("{}", { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
    });
    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    await expect(client.callPaidEndpoint({ slug: "gatekeeper" })).rejects.toThrow(/broadcast failed/);
    expect(ledger.getUsage24h().usedSompi).toBe(0n);
  });

  it("MEDIUM: mpp-session 402 still rolls back the reservation", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const policy = compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const sessionReq = {
      amount: "60000000",
      currency: "KAS",
      recipient: key.address,
      methodDetails: { network: "kaspa:testnet-10", sessionType: "prepaid", nonce: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" },
    };
    const wwwAuth =
      `Payment id="s", realm="gw-testnet.kasgate.app", method="kaspa", intent="session", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(sessionReq)).toString("base64url")}"`;
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/v1/prepaid/challenge")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, string>;
        return new Response(
          JSON.stringify({
            nonce: "nonce_r3_1234567890abcdef1234",
            message: "KasGate\nPurpose: prepaid-debit",
            slug: b.slug,
            payer_address: b.payer_address,
            method: b.method,
            path: b.path,
            body_hash: b.body_hash,
            amount_sompi: "60000000",
          }),
          { status: 201 },
        );
      }
      return new Response("{}", { status: 402, headers: { "WWW-Authenticate": wwwAuth } });
    });
    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PaymentRejectedError);
    expect(ledger.getUsage24h().usedSompi).toBe(0n);
  });

  it("LOW: kasgate-mcp init respects KASGATE_NETWORK=testnet-10 when --network is omitted", async () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    let out = "";
    const code = await runCli(["init", "--wallet", walletPath, "--non-interactive"], { KASGATE_NETWORK: "testnet-10" }, {
      stdout: (t) => {
        out += t;
      },
      stderr: () => {},
    });
    expect(code).toBe(0);
    expect(loadWallet(walletPath).wallet.network).toBe("testnet-10");
    expect(out).toContain("kaspatest:");

    const walletPath2 = path.join(dir, "wallet2.json");
    await runCli(["init", "--wallet", walletPath2, "--network", "mainnet", "--non-interactive"], { KASGATE_NETWORK: "testnet-10" }, {
      stdout: () => {},
      stderr: () => {},
    });
    expect(loadWallet(walletPath2).wallet.network).toBe("mainnet");
  });
});
