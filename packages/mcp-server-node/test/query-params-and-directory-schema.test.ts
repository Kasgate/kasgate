import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  defaultPolicy,
  encodeQueryParams,
  HEADER_AGENT_BUDGET_KEY,
  KasGateAgentClient,
  KaspaAgentKey,
  MCP_TOOLS,
  McpStdioServer,
  resolveEffectivePolicy,
  SERVER_VERSION,
  SpendLedger,
  ValidationError,
} from "../src/index.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-013-"));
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

function makeClient(opts?: { agentBudgetKey?: string }) {
  const dir = makeTmpDir();
  const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
  const key = KaspaAgentKey.fromHex("55".repeat(32), "testnet-10");
  const policy = resolveEffectivePolicy(defaultPolicy(), {});
  const signerSpy = vi.fn(async () => ({
    rail: "x402" as const,
    headers: { "PAYMENT-SIGNATURE": "sig-ok" },
    txid: "cc".repeat(32),
  }));
  const seen: Array<{ url: string; paid: boolean; agentKey: string | null }> = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const headers = new Headers(init?.headers);
    const paid = headers.has("PAYMENT-SIGNATURE") || headers.has(HEADER_AGENT_BUDGET_KEY);
    seen.push({ url: String(url), paid, agentKey: headers.get(HEADER_AGENT_BUDGET_KEY) });
    if (String(url).includes("/v1/directory")) {
      return new Response(JSON.stringify({ endpoints: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (paid) {
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return make402Response(60_000_000n);
  });
  const client = new KasGateAgentClient({
    key,
    policy,
    ledger,
    gatewayUrl: "https://gw-testnet.kasgate.app",
    fetch: fetchMock,
    paymentProvider: signerSpy,
    ...(opts?.agentBudgetKey ? { env: { KASGATE_MAX_PER_CALL_KAS: "1" } } : {}),
    ...(opts?.agentBudgetKey ? { agentBudgetKey: opts.agentBudgetKey } : {}),
  });
  return { client, fetchMock, signerSpy, seen, ledger };
}

describe("call_paid_endpoint query parameters", () => {
  it("advertises optional query on the call_paid_endpoint tool schema", () => {
    const tool = MCP_TOOLS.find((t) => t.name === "call_paid_endpoint");
    const props = (tool?.inputSchema as { properties?: Record<string, unknown> }).properties;
    expect(props?.query).toBeDefined();
  });

  it("encodes string, number, boolean, and special characters on both the 402 probe and the paid retry", async () => {
    const budgetKey = "kgb_scoped_query_key_123";
    const { client, seen, signerSpy } = makeClient({ agentBudgetKey: budgetKey });
    const query = {
      q: "a b?c=d&e#f",
      url: "https://example.com/a?b=1&c=2",
      n: 42,
      flag: true,
      off: false,
      uni: "caf\u00e9 \u2603",
    };
    const result = await client.callPaidEndpoint({ slug: "kaspa-tx-decode", query });
    expect(result.status).toBe(200);
    // Agent budget key mode pays with the key on the second request and never signs with the local wallet.
    expect(signerSpy).toHaveBeenCalledTimes(0);

    const expected = new URL("https://gw-testnet.kasgate.app/p/kaspa-tx-decode");
    const params = new URLSearchParams();
    params.set("q", query.q);
    params.set("url", query.url);
    params.set("n", "42");
    params.set("flag", "true");
    params.set("off", "false");
    params.set("uni", query.uni);
    expected.search = params.toString();
    const expectedUrl = expected.toString();

    const paidCalls = seen.filter((s) => s.url.includes("/p/"));
    expect(paidCalls).toHaveLength(2);
    expect(paidCalls[0]?.paid).toBe(false);
    expect(paidCalls[1]?.paid).toBe(true);
    expect(paidCalls[0]?.url).toBe(expectedUrl);
    expect(paidCalls[1]?.url).toBe(expectedUrl);
    // The unpaid probe must not carry the agent budget key (the gateway debits it on arrival).
    expect(paidCalls[0]?.agentKey).toBeNull();
    expect(paidCalls[1]?.agentKey).toBe(budgetKey);
    expect(paidCalls[1]?.agentKey).toBe(budgetKey);
    expect(new URL(expectedUrl).pathname.startsWith("/p/")).toBe(true);
    expect(result.url).toBe(expectedUrl);
  });

  it("forwards query through the MCP tools/call path", async () => {
    const { client, seen } = makeClient();
    const server = new McpStdioServer(client);
    const resp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 7,
      method: "tools/call",
      params: {
        name: "call_paid_endpoint",
        arguments: { slug: "weather", query: { city: "Hanoi", days: 2, metric: true } },
      },
    });
    expect(resp?.error).toBeUndefined();
    const calls = seen.filter((s) => s.url.includes("/p/weather"));
    expect(calls).toHaveLength(2);
    expect(calls[0]?.url).toBe("https://gw-testnet.kasgate.app/p/weather?city=Hanoi&days=2&metric=true");
    expect(calls[1]?.url).toBe(calls[0]?.url);
  });

  it("rejects invalid query before any HTTP fetch or wallet signing", async () => {
    const cases: unknown[] = [
      null,
      "txid=abc",
      12,
      true,
      ["a"],
      { nested: { a: 1 } },
      { arr: ["a"] },
      { missing: undefined },
      { bad: null },
      { bad: Number.NaN },
      { bad: Number.POSITIVE_INFINITY },
      { bad: Number.NEGATIVE_INFINITY },
      { "": "x" },
      { "bad\nkey": "x" },
      { ok: "bad\nvalue" },
      { ok: "bad\u0000value" },
      { ok: "bad\u007fvalue" },
      JSON.parse('{"__proto__": "polluted"}'),
      { constructor: "x" },
      { prototype: "x" },
    ];

    for (const query of cases) {
      const { client, fetchMock, signerSpy } = makeClient();
      await expect(
        client.callPaidEndpoint({ slug: "kaspa-utxos", query: query as Record<string, string> }),
      ).rejects.toBeInstanceOf(ValidationError);
      expect(fetchMock).not.toHaveBeenCalled();
      expect(signerSpy).not.toHaveBeenCalled();
    }
  });

  it("rejects invalid query passed through MCP before any HTTP fetch or signing", async () => {
    const { client, fetchMock, signerSpy } = makeClient();
    const server = new McpStdioServer(client);
    const resp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 8,
      method: "tools/call",
      params: { name: "call_paid_endpoint", arguments: { slug: "weather", query: null } },
    });
    const result = resp?.result as { isError?: boolean; content: Array<{ text: string }> };
    expect(result.isError).toBe(true);
    expect(result.content[0]?.text).toContain("query must be a plain object");
    expect(fetchMock).not.toHaveBeenCalled();
    expect(signerSpy).not.toHaveBeenCalled();
  });

  it("bounds key length, value length, and parameter count", () => {
    expect(() => encodeQueryParams({ ["k".repeat(129)]: "v" })).toThrow(ValidationError);
    expect(() => encodeQueryParams({ k: "v".repeat(4097) })).toThrow(ValidationError);
    const many: Record<string, string> = {};
    for (let i = 0; i < 65; i++) many[`k${i}`] = "v";
    expect(() => encodeQueryParams(many)).toThrow(ValidationError);
    expect(encodeQueryParams({ ["k".repeat(128)]: "v".repeat(4096) })).toContain("k");
    expect(encodeQueryParams(undefined)).toBeNull();
    expect(encodeQueryParams({})).toBeNull();
  });
});

describe("list_directory input_schema, example_url, and pay_to_mode", () => {
  it("surfaces listing input metadata when present and stays stable when absent", async () => {
    const dir = makeTmpDir();
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const key = KaspaAgentKey.fromHex("66".repeat(32), "testnet-10");
    const policy = resolveEffectivePolicy(defaultPolicy(), {});
    const schema = {
      type: "object",
      properties: { txid: { type: "string" } },
      required: ["txid"],
    };
    const fetchMock = vi.fn(async () => {
      return new Response(
        JSON.stringify({
          endpoints: [
            {
              slug: "kaspa-tx-decode",
              name: "Decode Kaspa transaction",
              price_sompi: 60000000,
              input_schema: schema,
              example_url: "https://gw-testnet.kasgate.app/p/kaspa-tx-decode?txid=" + "ab".repeat(32),
              pay_to_mode: "static",
            },
            {
              slug: "plain-feed",
              name: "Plain feed",
              price_sompi: 60000000,
            },
            {
              slug: "null-meta",
              name: "Null metadata",
              input_schema: null,
              example_url: null,
              pay_to_mode: null,
            },
            {
              slug: "bad-meta",
              input_schema: ["not", "an", "object"],
              example_url: 12,
              pay_to_mode: { mode: "static" },
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: fetchMock,
    });
    const entries = await client.listDirectory();
    expect(entries).toHaveLength(4);
    expect(entries[0]?.input_schema).toEqual(schema);
    expect(entries[0]?.example_url).toContain("/p/kaspa-tx-decode?txid=");
    expect(entries[0]?.pay_to_mode).toBe("static");
    expect(entries[1]?.input_schema).toBeNull();
    expect(entries[1]?.example_url).toBeNull();
    expect(entries[1]?.pay_to_mode).toBeNull();
    expect(entries[2]?.input_schema).toBeNull();
    expect(entries[2]?.example_url).toBeNull();
    expect(entries[2]?.pay_to_mode).toBeNull();
    expect(entries[3]?.input_schema).toBeNull();
    expect(entries[3]?.example_url).toBeNull();
    expect(entries[3]?.pay_to_mode).toBeNull();
  });
});

describe("package version", () => {
  it("reports 0.1.7", () => {
    expect(SERVER_VERSION).toBe("0.1.7");
    const pkg = JSON.parse(fs.readFileSync(new URL("../package.json", import.meta.url), "utf8")) as { version: string };
    expect(pkg.version).toBe("0.1.7");
  });
});
