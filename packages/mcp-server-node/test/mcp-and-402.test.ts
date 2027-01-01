import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildMppAuthorizationHeader,
  buildX402SignatureHeader,
  compilePolicy,
  createWallet,
  KasGateAgentClient,
  MCP_TOOLS,
  McpStdioServer,
  parse402Challenges,
  ProtocolError,
  SpendLedger,
} from "../src/index.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-e2e-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("MCP Stdio Server and End-to-End HTTP 402 / MPP Flows", () => {
  it("exposes ONLY the safe tools and rejects policy-mutation or key-export calls", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "mainnet" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const client = new KasGateAgentClient({ key, policy, ledger });
    const server = new McpStdioServer(client);

    const listResp = await server.handleRequest({ jsonrpc: "2.0", id: 1, method: "tools/list" });
    expect(listResp?.error).toBeUndefined();
    const tools = (listResp?.result as { tools: Array<{ name: string }> }).tools;
    expect(tools.map((t) => t.name)).toEqual([
      "list_directory",
      "quote_endpoint",
      "call_paid_endpoint",
      "wallet_status",
      "budget_status",
      "agent_ledger_summary",
      "vault_open",
      "vault_check",
      "vault_close",
      "pay_invoice_with_kas",
    ]);
    expect(MCP_TOOLS).toHaveLength(10);

    for (const forbidden of [
      "set_policy",
      "raise_cap",
      "update_daily_cap",
      "clear_spend_ledger",
      "add_allowed_slug",
      "export_private_key",
    ]) {
      const resp = await server.handleRequest({
        jsonrpc: "2.0",
        id: 99,
        method: "tools/call",
        params: { name: forbidden, arguments: {} },
      });
      expect(resp?.error?.code).toBe(-32602);
    }
  });

  it("handles full stdio JSON-RPC 2.0 session over streams with zero stdout pollution", async () => {
    const dir = makeTmpDir();
    const secretHex = "22".repeat(32);
    const { key } = createWallet({
      walletPath: path.join(dir, "wallet.json"),
      network: "testnet-10",
      privateKeyHex: secretHex,
    });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));

    const mockFetch = vi.fn(async (url: string) => {
      if (url.endsWith("/balance")) {
        return new Response(JSON.stringify({ balance: 1_250_000_000 }), { status: 200 });
      }
      if (url.endsWith("/v1/directory")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                slug: "kas-price",
                name: "KAS Spot Price",
                description: "Real-time KAS/USD feed",
                category: "market-data",
                price_sompi: 60000000,
                price_kas: "0.6",
                methods: ["GET"],
              },
              {
                slug: "gatekeeper",
                name: "GateKeeper Kaspa RPC",
                description: "Kaspa L1 lookups",
                category: "blockchain",
                price_sompi: 60000000,
                price_kas: "0.6",
                methods: ["GET"],
              },
            ],
          }),
          { status: 200 },
        );
      }
      return new Response("not found", { status: 404 });
    });

    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });
    const server = new McpStdioServer(client);

    const stdin = new PassThrough();
    const stdout = new PassThrough();
    const stderr = new PassThrough();
    const outChunks: string[] = [];
    stdout.on("data", (chunk: Buffer) => outChunks.push(chunk.toString("utf8")));

    const servePromise = server.serveStdio(stdin, stdout, stderr);

    stdin.write(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2025-03-26" } }) + "\n");
    stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
    stdin.write(JSON.stringify({ jsonrpc: "2.0", id: 2, method: "ping" }) + "\n");
    stdin.write(JSON.stringify({ jsonrpc: "2.0", id: 3, method: "tools/call", params: { name: "wallet_status", arguments: {} } }) + "\n");
    stdin.write(JSON.stringify({ jsonrpc: "2.0", id: 4, method: "tools/call", params: { name: "list_directory", arguments: { search: "price" } } }) + "\n");
    stdin.end();

    await servePromise;

    const rawOut = outChunks.join("");
    expect(rawOut.toLowerCase()).not.toContain(secretHex);

    const lines = rawOut.trim().split("\n");
    expect(lines).toHaveLength(4);
    const messages = lines.map((line) => JSON.parse(line) as { id: number; result?: Record<string, unknown> });
    expect(messages[0]?.id).toBe(1);
    expect(messages[0]?.result?.protocolVersion).toBe("2025-03-26");
    expect(messages[1]?.id).toBe(2);

    const statusPayload = JSON.parse(
      ((messages[2]?.result?.content as Array<{ text: string }>)[0]!).text,
    ) as { address: string; balanceKas: string };
    expect(statusPayload.address).toBe(key.address);
    expect(statusPayload.balanceKas).toBe("12.5");

    const dirPayload = JSON.parse(
      ((messages[3]?.result?.content as Array<{ text: string }>)[0]!).text,
    ) as Array<{ slug: string }>;
    expect(dirPayload).toHaveLength(1);
    expect(dirPayload[0]?.slug).toBe("kas-price");
  });

  it("completes MPP method=kaspa session 402 flow natively with Schnorr signing and updates spendHeadroom", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));

    const chargeReq = {
      amount: "60000000",
      currency: "KAS",
      recipient: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
      methodDetails: {
        network: "kaspa:testnet-10",
        merchantAddress: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
        merchantAmountSompi: "40000000",
        feeAddress: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
        feeAmountSompi: "20000000",
        memo: "abcdef0123456789abcdef0123456789",
      },
    };
    const sessionReq = {
      amount: "60000000",
      currency: "KAS",
      recipient: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
      methodDetails: {
        network: "kaspa:testnet-10",
        sessionType: "prepaid",
        nonce: "fedcba9876543210fedcba9876543210",
        depositUrl: "https://gw-testnet.kasgate.app/v1/prepaid/deposits",
      },
    };
    const combinedWwwAuth =
      `Payment id="ch_charge", realm="gw-testnet.kasgate.app", method="kaspa", intent="charge", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(chargeReq)).toString("base64url")}", ` +
      `Payment id="ch_session", realm="gw-testnet.kasgate.app", method="kaspa", intent="session", expires="2027-01-01T00:00:00Z", request="${Buffer.from(JSON.stringify(sessionReq)).toString("base64url")}"`;

    const receiptB64 = Buffer.from(
      JSON.stringify({
        status: "success",
        method: "kaspa",
        intent: "session",
        challengeId: "ch_session",
        reference: "debit-001",
      }),
    ).toString("base64url");

    const seenAuthHeaders: string[] = [];
    const mockFetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/v1/prepaid/challenge")) {
        const reqBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, string>;
        return new Response(
          JSON.stringify({
            nonce: "server_prepaid_nonce_1234567890ab",
            message: `KasGate\nPurpose: prepaid-debit\nNonce: server_prepaid_nonce_1234567890ab`,
            slug: reqBody.slug,
            payer_address: reqBody.payer_address,
            method: reqBody.method,
            path: reqBody.path,
            body_hash: reqBody.body_hash,
            amount_sompi: "60000000",
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (!hdrs.Authorization) {
        return new Response(JSON.stringify({ error: "payment_required" }), {
          status: 402,
          headers: { "WWW-Authenticate": combinedWwwAuth },
        });
      }
      seenAuthHeaders.push(hdrs.Authorization);
      return new Response(JSON.stringify({ kasUsd: 0.145 }), {
        status: 200,
        headers: { "Payment-Receipt": receiptB64, "Content-Type": "application/json" },
      });
    });

    const client = new KasGateAgentClient({ key, policy, ledger, fetch: mockFetch });

    // Quote first: must not spend anything
    const quote = await client.quoteEndpoint({ slug: "kas-price" });
    expect(quote.paymentRequired).toBe(true);
    expect(quote.priceKas).toBe("0.6");
    expect(quote.availableRails).toEqual(["mpp-charge", "mpp-session"]);
    expect(quote.policy.allowed).toBe(true);
    expect(ledger.getUsage24h().usedSompi).toBe(0n);

    // Execute paid call
    const res = await client.callPaidEndpoint({ slug: "kas-price" });
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ kasUsd: 0.145 });
    expect(res.payment?.rail).toBe("mpp-session");
    expect(res.payment?.receiptPresent).toBe(true);
    expect(res.payment?.reference).toBe("debit-001");
    expect(res.spendHeadroom.dailyUsedKas).toBe("0.6");
    expect(res.spendHeadroom.dailyRemainingKas).toBe("24.4");
    expect(seenAuthHeaders[0]?.startsWith("Payment ")).toBe(true);

    // Verify Schnorr signature inside Authorization: Payment credential
    const token = seenAuthHeaders[0]!.slice("Payment ".length);
    const decoded = JSON.parse(Buffer.from(token, "base64url").toString("utf8")) as {
      challenge: { id: string; intent: string };
      payload: { type: string; signature: string; payerAddress: string; nonce: string };
    };
    expect(decoded.challenge.id).toBe("ch_session");
    expect(decoded.payload.type).toBe("prepaid");
    expect(decoded.payload.payerAddress).toBe(key.address);
    expect(decoded.payload.signature).toMatch(/^[0-9a-f]{128}$/);
  });

  it("supports x402 PAYMENT-REQUIRED / PAYMENT-SIGNATURE / PAYMENT-RESPONSE flow and rejects network mismatch", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "mainnet" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));

    const x402Challenge = {
      x402Version: 2,
      accepts: [
        {
          scheme: "exact",
          network: "kaspa:mainnet",
          amount: "100000000",
          payTo: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
          extra: { nonce: "00112233445566778899aabbccddeeff" },
        },
      ],
    };
    const paymentRequiredB64 = Buffer.from(JSON.stringify(x402Challenge), "utf8").toString("base64");
    const fakeTxId = "a".repeat(64);
    const paymentResponseB64 = Buffer.from(
      JSON.stringify({ success: true, transaction: fakeTxId, network: "kaspa:mainnet" }),
      "utf8",
    ).toString("base64");

    const mockFetch = vi.fn(async (_url: string, init?: RequestInit) => {
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (!hdrs["PAYMENT-SIGNATURE"]) {
        return new Response(JSON.stringify({ error: "payment_required" }), {
          status: 402,
          headers: { "PAYMENT-REQUIRED": paymentRequiredB64 },
        });
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "PAYMENT-RESPONSE": paymentResponseB64 },
      });
    });

    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      fetch: mockFetch,
      paymentProvider: async ({ challenges, key: k }) => {
        const ch = challenges.x402!;
        const sig = k.signPayerProof(ch.nonce, fakeTxId);
        return {
          rail: "x402",
          txid: fakeTxId,
          reference: fakeTxId,
          headers: {
            "PAYMENT-SIGNATURE": buildX402SignatureHeader({
              challenge: ch,
              txId: fakeTxId,
              payerAddress: k.address,
              payerSignature: sig,
            }),
          },
        };
      },
    });

    const res = await client.callPaidEndpoint({ slug: "demo-x402" });
    expect(res.status).toBe(200);
    expect(res.payment?.rail).toBe("x402");
    expect(res.payment?.txid).toBe(fakeTxId);
    expect(res.payment?.receiptPresent).toBe(true);
    expect(res.spendHeadroom.dailyUsedKas).toBe("1");

    // Verify MPP charge header builder & network mismatch rejection
    const testnetHeaders = new Headers({
      "PAYMENT-REQUIRED": Buffer.from(
        JSON.stringify({
          x402Version: 2,
          accepts: [
            {
              scheme: "exact",
              network: "kaspa:testnet-10",
              amount: "100000000",
              payTo: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
            },
          ],
        }),
      ).toString("base64"),
    });
    expect(parse402Challenges(testnetHeaders).network).toBe("kaspa:testnet-10");

    const mismatchClient = new KasGateAgentClient({
      key,
      policy,
      ledger,
      fetch: async () => new Response("", { status: 402, headers: testnetHeaders }),
    });
    await expect(mismatchClient.callPaidEndpoint({ slug: "wrong-net" })).rejects.toThrow(ProtocolError);

    // Quick sanity check on buildMppAuthorizationHeader for txid payload
    const header = buildMppAuthorizationHeader(
      {
        id: "ch_1",
        realm: "gw.kasgate.app",
        method: "kaspa",
        intent: "charge",
        expires: "2027-01-01T00:00:00Z",
        requestB64: "e30",
        digest: null,
        amountSompi: 60000000n,
        currency: "KAS",
        recipient: "kaspa:q",
        network: "kaspa:mainnet",
        chargeDetails: null,
        sessionDetails: null,
      },
      { type: "txid", txid: fakeTxId },
    );
    expect(header.startsWith("Payment ")).toBe(true);
  });
});
