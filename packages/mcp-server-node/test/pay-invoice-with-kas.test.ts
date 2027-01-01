import { mkdtempSync, rmSync, readFileSync, writeFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  KaspaAgentKey,
  KasGateAgentClient,
  McpStdioServer,
  compilePolicy,
  sompiToKas,
  SpendLedger,
  type FetchLike,
} from "../src/index.js";

type Rec = Record<string, unknown>;
const QUOTE = "11111111-1111-4111-8111-111111111111";
const PAYMENT = "22222222-2222-4222-8222-222222222222";
const RECIPIENT = "0x1234567890123456789012345678901234567890";
const PAYOUT = "cc".repeat(32);
const EXTERNAL = "https://store.example.com/resource";

describe("pay_invoice_with_kas", () => {
  let dir: string;
  let ledger: SpendLedger;
  let calls: { method: string; url: string; body: Rec | null; headers: Headers }[];
  let externalCalls: { url: string; init: RequestInit | undefined }[];
  let env: NodeJS.ProcessEnv;
  let network: "testnet-10" | "mainnet";
  let key: KaspaAgentKey;
  let config: Rec;
  let quote: Rec;
  let payment: Rec;
  let cost: number;
  let secret: string;
  let mutateQuote: (q: Rec) => void;
  let mutatePayment: (p: Rec) => void;
  let failures: Record<string, { status: number; body: Rec; headers?: Record<string, string> }>;
  let challenge: Rec;
  let useHeader: boolean;
  let broadcastMode: "ok" | "reject" | "network";
  let externalRedirect: boolean;
  let contentStatus: number;
  let reservedAtBroadcast: unknown[];

  const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

  function challengeFor(standard = false): Rec {
    return {
      x402Version: 2,
      accepts: [{
        scheme: "exact",
        network: "eip155:8453",
        asset: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        amount: "1000000",
        payTo: RECIPIENT,
        maxTimeoutSeconds: 600,
        extra: standard
          ? { name: "USD Coin", version: "2" }
          : {
              assetTransferMethod: "transaction-proof",
              binding: "instrument",
              expiresAt: new Date(Date.now() + 600000).toISOString(),
              credential: "private-challenge-credential-123456",
            },
      }],
    };
  }

  beforeEach(() => {
    dir = mkdtempSync(path.join(tmpdir(), "kasgate-invoice-"));
    ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    calls = [];
    externalCalls = [];
    env = { KASGATE_INVOICE_PAYMENTS_ENABLED: "true" };
    network = "testnet-10";
    key = KaspaAgentKey.fromHex("11".repeat(32), network);
    config = {
      enabled: true,
      kill_switch_active: false,
      simulated: true,
      network: "kaspa:testnet-10",
      rails: [
        { rail: "base:usdc", chain: "base", asset: "USDC", decimals: 6, x402_supported: true },
        { rail: "solana:usdt", chain: "solana", asset: "USDT", decimals: 6, x402_supported: false },
      ],
      limits: {
        max_payment_usd: "250",
        daily_recipient_cap_usd: "500",
        daily_global_cap_usd: "10000",
        min_invoice_ttl_seconds: 240,
        max_quote_ttl_seconds: 900,
        send_close_buffer_seconds: 60,
        platform_fee_bps: 0,
        partner_commission_bps: 0,
      },
    };
    quote = {};
    payment = {};
    cost = 100_000_000;
    secret = "";
    mutateQuote = () => {};
    mutatePayment = () => {};
    failures = {};
    challenge = challengeFor();
    useHeader = true;
    broadcastMode = "ok";
    externalRedirect = false;
    contentStatus = 200;
    reservedAtBroadcast = [];
  });

  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  const fetchMock: FetchLike = async (input, init) => {
    const url = new URL(input);
    const method = init?.method ?? "GET";
    const headers = new Headers(init?.headers);
    const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Rec) : null;
    calls.push({ method, url: input, body, headers });
    const prefix = "/v1/invoice-swaps";
    const route = url.pathname.startsWith(prefix) ? url.pathname.slice(prefix.length) : url.pathname;
    const failure = failures[method + " " + route];
    if (failure) return json(failure.body, failure.status, failure.headers);

    if (method === "GET" && route === "/config") return json(config);
    if (method === "POST" && route === "/quotes") {
      const b = body!;
      const solana = b.chain === "solana";
      quote = {
        quote_id: QUOTE,
        network: config.network,
        source: b.source,
        rail: solana ? "solana:usdt" : "base:usdc",
        chain: b.chain,
        asset: b.asset,
        recipient_address: b.recipient_address,
        output_amount: b.amount,
        output_amount_atomic: "1000000",
        output_decimals: 6,
        refund_address: b.refund_address,
        deposit_amount_sompi: cost,
        deposit_amount_kas: sompiToKas(BigInt(cost)),
        platform_fee_sompi: 0,
        platform_fee_kas: "0",
        total_buyer_sompi: cost,
        total_buyer_kas: sompiToKas(BigInt(cost)),
        oracle_kas_usd: "1",
        spread_bps: 50,
        quote_expires_at: new Date(Date.now() + 500000).toISOString(),
        send_expires_at: new Date(Date.now() + 440000).toISOString(),
        invoice_expires_at: b.invoice_expires_at,
        simulated: config.simulated,
        duplicate_warning: false,
      };
      mutateQuote(quote);
      return json(quote, 201);
    }
    if (method === "POST" && route === "/payments") {
      secret = headers.get("X-Payment-Secret") ?? "";
      payment = {
        ...quote,
        payment_id: PAYMENT,
        deposit_address: KaspaAgentKey.fromHex("33".repeat(32), network).address,
        status: "awaiting_payment",
        buyer_kas_txid: null,
        payout_tx_hash: null,
        refund_txid: null,
        refund_amount_sompi: null,
        refund_amount_kas: null,
        actual_output_atomic: null,
      };
      mutatePayment(payment);
      return json(payment, 201);
    }
    if (route.startsWith("/payments/" + PAYMENT)) {
      if (!secret || headers.get("X-Payment-Secret") !== secret) {
        return json({ error: "not_found", message: "not found" }, 404);
      }
      if (method === "POST" && route.endsWith("/payment")) {
        payment.buyer_kas_txid = body!.txid;
        payment.status = "confirming";
      }
      if (method === "POST" && route.endsWith("/sync") && payment.buyer_kas_txid) {
        payment.status = "delivered";
        payment.payout_tx_hash = PAYOUT;
        payment.actual_output_atomic = "1000000";
      }
      return json(payment);
    }
    if (url.pathname.endsWith("/utxos")) {
      return json([{
        outpoint: { transactionId: "ee".repeat(32), index: 0 },
        utxoEntry: { amount: "2000000000", blockDaaScore: "100", isCoinbase: false },
      }]);
    }
    if (url.pathname.endsWith("/info/fee-estimate")) {
      return json({ normalBuckets: [{ feerate: 100 }] });
    }
    if (method === "POST" && url.pathname.endsWith("/transactions")) {
      reservedAtBroadcast = ledger.listEntries();
      if (broadcastMode === "network") throw new Error("connection lost");
      if (broadcastMode === "reject") return json({ error: "rejected" }, 400);
      return json({ transactionId: "ff".repeat(32) });
    }
    throw new Error("Unexpected request: " + method + " " + input);
  };

  const external: FetchLike = async (input, init) => {
    externalCalls.push({ url: input, init });
    if (externalRedirect) return new Response(null, { status: 302, headers: { Location: "https://127.0.0.1/" } });
    const h = new Headers(init?.headers);
    if (h.has("PAYMENT-SIGNATURE")) return json({ content: "paid content" }, contentStatus);
    return json(challenge, 402, useHeader
      ? { "PAYMENT-REQUIRED": Buffer.from(JSON.stringify(challenge)).toString("base64") }
      : {});
  };

  function make(budgetKey?: string): { client: KasGateAgentClient; call: (args: Rec) => Promise<{ data: Rec; isError: boolean; text: string }> } {
    if (key.network !== network) key = KaspaAgentKey.fromHex("11".repeat(32), network);
    const client = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      fetch: fetchMock,
      invoiceExternalFetch: external,
      env,
      ...(budgetKey ? { agentBudgetKey: budgetKey } : {}),
    });
    const server = new McpStdioServer(client);
    return {
      client,
      call: async (args) => {
        const res = await server.handleRequest({
          jsonrpc: "2.0",
          id: 1,
          method: "tools/call",
          params: { name: "pay_invoice_with_kas", arguments: args },
        });
        const result = res?.result as { content: { text: string }[]; isError?: boolean };
        const text = result.content[0]!.text;
        return { data: JSON.parse(text) as Rec, isError: result.isError === true, text };
      },
    };
  }

  const invoice = (seconds = 1200): Rec => ({
    action: "quote",
    invoice: {
      chain: "base",
      asset: "USDC",
      recipient_address: RECIPIENT,
      amount: "1",
      invoice_expires_at: new Date(Date.now() + seconds * 1000).toISOString(),
      invoice_reference: "invoice-1",
      store_domain: "store.example.com",
    },
  });
  const execute = (overrides: Rec = {}): Rec => ({
    action: "execute",
    quote_id: QUOTE,
    max_total_kas: "2",
    idempotency_key: "attempt-1",
    ...overrides,
  });
  const count = (method: string, suffix: string) =>
    calls.filter((c) => c.method === method && new URL(c.url).pathname.endsWith(suffix)).length;
  const broadcasts = () => count("POST", "/transactions");

  it("returns a clean unavailable result on disabled Mainnet without spending", async () => {
    network = "mainnet";
    config.enabled = false;
    config.simulated = false;
    config.network = "kaspa:mainnet";
    const { call } = make();
    for (const args of [invoice(), execute()]) {
      calls = [];
      const r = await call(args);
      expect(r.isError).toBe(false);
      expect(r.data).toMatchObject({
        ok: false,
        available: false,
        status: "not_available",
        error: "not_available_on_network",
        message: "Pay any invoice with KAS is not available on this network.",
        spent_kas: "0",
      });
      expect(calls.map((c) => c.method + " " + new URL(c.url).pathname)).toEqual(["GET /v1/invoice-swaps/config"]);
    }
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("stops on the kill switch or a mismatched gateway network", async () => {
    const { call } = make();
    config.kill_switch_active = true;
    expect((await call(invoice())).data.status).toBe("not_available");
    config.kill_switch_active = false;
    config.network = "kaspa:mainnet";
    expect((await call(invoice())).data.status).toBe("not_available");
    expect(count("POST", "/quotes")).toBe(0);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("requires the owner to enable invoice payments locally", async () => {
    delete env.KASGATE_INVOICE_PAYMENTS_ENABLED;
    const r = await make().call(invoice());
    expect(r.data.error).toBe("locally_disabled");
    expect(calls).toHaveLength(1);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("quotes, pays once, records the spend, and tracks delivery", async () => {
    const { call } = make();
    const q = await call(invoice());
    expect(q.isError).toBe(false);
    expect(q.data).toMatchObject({ status: "quoted", quote_id: QUOTE, simulated: true, refund_address: key.address });
    expect(calls[0]!.url).toMatch(/\/v1\/invoice-swaps\/config$/);
    expect(calls.find((c) => c.url.endsWith("/quotes"))!.body).toMatchObject({
      chain: "base", asset: "USDC", recipient_address: RECIPIENT, amount: "1",
      refund_address: key.address, source: "mcp", invoice_reference: "invoice-1",
    });
    expect(ledger.listEntries()).toHaveLength(0);

    const paid = await call(execute());
    expect(paid.isError).toBe(false);
    expect(paid.data).toMatchObject({ payment_id: PAYMENT, status: "confirming" });
    const create = calls.find((c) => c.method === "POST" && c.url.endsWith("/v1/invoice-swaps/payments"))!;
    expect(create.body).toEqual({ quote_id: QUOTE, max_total_kas: "2", confirmed: true, outreach_opt_in: false });
    expect(create.headers.get("Idempotency-Key")).toBe("attempt-1");
    expect(secret.length).toBeGreaterThanOrEqual(32);

    expect(reservedAtBroadcast).toHaveLength(1);
    expect(reservedAtBroadcast[0]).toMatchObject({ state: "reserved", slug: "pay-any-invoice" });
    const entries = ledger.listEntries();
    expect(entries).toHaveLength(1);
    expect(entries[0]!.state).toBeUndefined();
    const total = BigInt(entries[0]!.amountSompi);
    expect(total).toBeGreaterThan(BigInt(cost));
    expect(paid.data.spent_sompi).toBe(total.toString());

    const submission = calls.find((c) => c.url.endsWith("/payment"))!;
    expect(submission.body!.txid).toBe(paid.data.buyer_kas_txid);

    const repeated = await call(execute());
    expect(repeated.data.status).toBe("delivered");
    const status = await call({ action: "status", payment_id: PAYMENT });
    expect(status.data).toMatchObject({ status: "delivered", payout_tx_hash: PAYOUT, exact_delivery_verified: true });
    expect(broadcasts()).toBe(1);
    expect(count("POST", "/v1/invoice-swaps/payments")).toBe(1);
    expect(ledger.listEntries()).toHaveLength(1);
    for (const r of [q, paid, repeated, status]) expect(r.text).not.toContain(secret);
    expect(statSync(path.join(dir, "invoice-payments.json")).mode & 0o777).toBe(0o600);

    const conflict = await call(execute({ idempotency_key: "attempt-2" }));
    expect(conflict.data.error).toBe("conflict");
    expect(broadcasts()).toBe(1);
  });

  it("refuses payments over wallet, per agent, daily, maximum, and recipient limits", async () => {
    cost = 600_000_000;
    const a = make();
    expect((await a.call(invoice())).data.within_budget).toBe(false);
    const over = await a.call(execute({ max_total_kas: "10" }));
    expect(over.data.error).toBe("budget_or_policy_blocked");

    cost = 100_000_000;
    rmSync(path.join(dir, "invoice-payments.json"));
    env.KASGATE_AGENT_CAPS = JSON.stringify({ agents: { treasury: { maxPerCallKas: "0.5" } } });
    const b = make();
    await b.call(invoice());
    expect((await b.call(execute())).data.error).toBe("budget_or_policy_blocked");

    delete env.KASGATE_AGENT_CAPS;
    const c = make();
    // The deposit fits, but the deposit plus the miner fee does not.
    const maxResult = await c.call(execute({ max_total_kas: "1" }));
    expect(maxResult.data.error).toBe("price_guard");

    env.KASGATE_INVOICE_ALLOWED_RECIPIENTS = "base:0x9999999999999999999999999999999999999999";
    const blocked = await c.call(execute());
    expect(blocked.isError).toBe(true);
    delete env.KASGATE_INVOICE_ALLOWED_RECIPIENTS;

    expect(broadcasts()).toBe(0);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("includes the network fee when checking per agent daily caps", async () => {
    env.KASGATE_AGENT_CAPS = JSON.stringify({ default: { dailyLimitKas: "1" } });
    const { call } = make();
    await call(invoice());
    const r = await call(execute());
    expect(r.data.error).toBe("budget_or_policy_blocked");
    expect(broadcasts()).toBe(0);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("counts previously recorded daily spending", async () => {
    ledger.recordSpend({ slug: "earlier", amountSompi: 24_500_000n * 100n, rail: "mpp-charge" });
    const { call } = make();
    await call(invoice());
    const r = await call(execute());
    expect(r.data.error).toBe("budget_or_policy_blocked");
    expect(broadcasts()).toBe(0);
  });

  it("fails closed when spending limits become malformed", async () => {
    const { call, client } = make();
    await call(invoice());
    writeFileSync(path.join(dir, "agent-caps.json"), "{bad", { mode: 0o600 });
    const r = await call(execute());
    expect(r.data.error).toBe("budget_or_policy_blocked");
    rmSync(path.join(dir, "agent-caps.json"));

    (client.policy as { maxPerPaymentSompi: unknown }).maxPerPaymentSompi = undefined;
    const broken = await call(execute());
    expect(broken.data.error).toBe("budget_or_policy_blocked");

    (client.policy as { maxPerPaymentSompi: unknown }).maxPerPaymentSompi = 500_000_000n;
    env.KASGATE_MAX_PER_CALL_KAS = "NaN";
    expect((await call(execute())).data.error).toBe("budget_or_policy_blocked");
    expect(count("POST", "/v1/invoice-swaps/payments")).toBe(0);
    expect(broadcasts()).toBe(0);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it.each([true, false])("refuses standard signed x402 payments (header: %s)", async (header) => {
    useHeader = header;
    challenge = challengeFor(true);
    const r = await make().call({ action: "quote", x402: { url: EXTERNAL } });
    expect(r.data).toMatchObject({ ok: false, status: "refused", error: "x402_unsupported", spent_kas: "0" });
    expect(String(r.data.message)).toContain("signed payment authorization");
    expect(count("POST", "/quotes")).toBe(0);
    expect(broadcasts()).toBe(0);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("pays a supported x402 challenge and retries the same request after delivery", async () => {
    const { call } = make();
    const q = await call({ action: "quote", x402: { url: EXTERNAL, method: "POST", body: '{"query":"data"}' } });
    expect(q.data.status).toBe("quoted");
    expect(calls.find((c) => c.url.endsWith("/quotes"))!.body).toMatchObject({
      source: "x402", chain: "base", asset: "USDC", amount: "1", recipient_address: RECIPIENT,
    });
    await call(execute());
    expect(externalCalls).toHaveLength(1);
    contentStatus = 402;
    const status = await call({ action: "status", payment_id: PAYMENT });
    expect(externalCalls).toHaveLength(2);
    const retry = externalCalls[1]!;
    expect(retry.url).toBe(EXTERNAL);
    expect(retry.init?.method).toBe("POST");
    expect(retry.init?.body).toBe(externalCalls[0]!.init?.body);
    const proof = JSON.parse(Buffer.from(new Headers(retry.init?.headers).get("PAYMENT-SIGNATURE")!, "base64").toString()) as Rec;
    expect(proof.payload).toMatchObject({ txHash: PAYOUT });
    expect(status.data.x402_response).toMatchObject({ delivered: false, http_status: 402 });
    expect(status.data.payment_proof).toEqual({ payout_tx_hash: PAYOUT });
    await call({ action: "status", payment_id: PAYMENT });
    expect(externalCalls).toHaveLength(2);
    expect(broadcasts()).toBe(1);
    for (const c of calls) {
      expect(JSON.stringify(c.body ?? {})).not.toContain("private-challenge-credential");
    }
    expect(JSON.stringify([q.data, status.data])).not.toContain("private-challenge-credential");
  });

  it("blocks unsafe external URLs, redirects, and oversized challenges", async () => {
    const { call } = make();
    for (const url of ["http://store.example.com/", "https://127.0.0.1/", "https://[::1]/", "https://localhost/", "https://user:pass@store.example.com/"]) {
      expect((await call({ action: "quote", x402: { url } })).data.error).toBe("unsafe_url");
    }
    expect(externalCalls).toHaveLength(0);
    externalRedirect = true;
    expect((await call({ action: "quote", x402: { url: EXTERNAL } })).data.error).toBe("unsafe_url");
    externalRedirect = false;
    useHeader = false;
    challenge.padding = "x".repeat(65536);
    expect((await call({ action: "quote", x402: { url: EXTERNAL } })).data.error).toBe("response_too_large");
    expect(broadcasts()).toBe(0);
  });

  it.each([
    ["unsupported_asset", 422],
    ["invoice_expiring", 422],
    ["quote_expired", 422],
    ["duplicate_invoice", 409],
    ["amount_out_of_range", 422],
    ["price_guard", 409],
    ["payment_unavailable", 503],
    ["rate_limited", 429],
  ])("maps gateway error %s", async (code, status) => {
    failures["POST /quotes"] = {
      status: status as number,
      body: { error: code, message: "raw internal partner details" },
      headers: { "Retry-After": "15" },
    };
    const r = await make().call(invoice());
    expect(r.isError).toBe(true);
    expect(r.data).toMatchObject({ ok: false, error: code, http_status: status, spent_kas: "0" });
    expect(r.text).not.toContain("raw internal partner details");
    expect(r.data.retry_after_seconds).toBe(15);
    expect(broadcasts()).toBe(0);
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("refuses changed payment terms, expiring invoices, and expired quotes before sending", async () => {
    const { call } = make();
    expect((await call(invoice(100))).data.error).toBe("invoice_expiring");
    mutateQuote = (q) => { q.recipient_address = "0x9999999999999999999999999999999999999999"; };
    expect((await call(invoice())).data.error).toBe("terms_mismatch");

    mutateQuote = () => {};
    await call(invoice());
    mutatePayment = (p) => { p.deposit_address = KaspaAgentKey.fromHex("33".repeat(32), "mainnet").address; };
    expect((await call(execute())).data.error).toBe("terms_mismatch");
    expect(broadcasts()).toBe(0);

    const file = path.join(dir, "invoice-payments.json");
    const stored = JSON.parse(readFileSync(file, "utf8")) as { records: { quote: Rec }[] };
    stored.records[0]!.quote.send_expires_at = new Date(Date.now() - 1000).toISOString();
    writeFileSync(file, JSON.stringify(stored), { mode: 0o600 });
    expect((await call(execute())).data.error).toBe("quote_expired");
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("keeps the reservation after an unknown broadcast and never sends twice", async () => {
    const { call } = make();
    await call(invoice());
    broadcastMode = "network";
    const r = await call(execute());
    expect(r.data.status).toBe("broadcast_unknown");
    expect(ledger.listEntries()).toHaveLength(1);
    failures["POST /payments/" + PAYMENT + "/payment"] = { status: 422, body: { error: "invalid_request", message: "not verified yet" } };
    const status = await call({ action: "status", payment_id: PAYMENT });
    expect(status.data.warnings).toHaveLength(1);
    await call(execute());
    expect(broadcasts()).toBe(1);
    expect(ledger.listEntries()).toHaveLength(1);

    delete failures["POST /payments/" + PAYMENT + "/payment"];
    const later = await call({ action: "status", payment_id: PAYMENT });
    expect(later.data.status).toBe("delivered");
    expect(broadcasts()).toBe(1);
  });

  it("releases the reservation when the node rejects the transaction", async () => {
    const { call } = make();
    await call(invoice());
    broadcastMode = "reject";
    const r = await call(execute());
    expect(r.data).toMatchObject({ error: "broadcast_rejected", spent_kas: "0" });
    expect(ledger.listEntries()).toHaveLength(0);
  });

  it("isolates payments between wallets and refuses budget key mode", async () => {
    const { call } = make();
    await call(invoice());
    await call(execute());
    key = KaspaAgentKey.fromHex("22".repeat(32), "testnet-10");
    const other = make();
    // restore the other key; make() keeps a key already on the selected network
    expect((await other.call({ action: "status", payment_id: PAYMENT })).data.error).toBe("not_found");

    key = KaspaAgentKey.fromHex("11".repeat(32), "testnet-10");
    const restricted = make("kgb_" + "a".repeat(40));
    expect((await restricted.call(invoice())).data.error).toBe("budget_key_restricted");
  });
});
