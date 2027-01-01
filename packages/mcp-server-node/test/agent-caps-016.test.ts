import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  agentBudgetKeyHash,
  defaultPolicy,
  HEADER_AGENT_BUDGET_KEY,
  KasGateAgentClient,
  KaspaAgentKey,
  loadAgentCapsConfig,
  MCP_TOOLS,
  McpStdioServer,
  parseAgentCapsJson,
  PolicyError,
  resolveEffectivePolicy,
  SERVER_VERSION,
  SpendLedger,
} from "../src/index.js";

const tmpDirs: string[] = [];
function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-agent-caps-"));
  tmpDirs.push(dir);
  return dir;
}
afterEach(() => {
  while (tmpDirs.length > 0) fs.rmSync(tmpDirs.pop()!, { recursive: true, force: true });
});

const BUDGET_KEY = "kgb_agentcaps_test_key_0001";
const GW = "https://gw-testnet.kasgate.app";

function make402(amountSompi: bigint): Response {
  const challenge = {
    x402Version: 2,
    accepts: [
      {
        scheme: "kaspa-exact-v1",
        network: "kaspa:testnet-10",
        amount: amountSompi.toString(),
        asset: "KAS",
        payTo: "kaspatest:qp47f29n6w902c7s09l6g5s3v5e3u3g3y0v8u3w6r0t5z2x4c6v8b0n2m4",
        maxTimeoutSeconds: 60,
        extra: { nonce: "nonce-agent-caps" },
      },
    ],
  };
  return new Response(JSON.stringify({ error: "payment_required" }), {
    status: 402,
    headers: { "Content-Type": "application/json", "PAYMENT-REQUIRED": Buffer.from(JSON.stringify(challenge)).toString("base64") },
  });
}

interface Seen {
  url: string;
  key: string | null;
}

function budgetFetch(opts: {
  price: bigint;
  seen: Seen[];
  payStatus?: number;
  payBody?: unknown;
  serverList?: unknown;
  delayMs?: number;
}) {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const key = new Headers(init?.headers).get(HEADER_AGENT_BUDGET_KEY);
    opts.seen.push({ url: String(url), key });
    if (String(url).includes("/api/agent-budgets/keys")) {
      if (opts.serverList !== undefined) {
        return new Response(JSON.stringify(opts.serverList), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ detail: "missing bearer token" }), { status: 401 });
    }
    if (key !== null) {
      if (opts.delayMs) await new Promise((r) => setTimeout(r, opts.delayMs));
      const status = opts.payStatus ?? 200;
      return new Response(JSON.stringify(opts.payBody ?? { ok: true }), { status, headers: { "Content-Type": "application/json" } });
    }
    return make402(opts.price);
  });
}

function makeBudgetClient(dir: string, fetchMock: typeof fetch | ReturnType<typeof vi.fn>, env: NodeJS.ProcessEnv, ledgerNow?: () => number) {
  const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"), ledgerNow);
  return new KasGateAgentClient({
    key: KaspaAgentKey.fromHex("66".repeat(32), "testnet-10"),
    policy: resolveEffectivePolicy(defaultPolicy(), env),
    ledger,
    agentBudgetKey: BUDGET_KEY,
    gatewayUrl: GW,
    fetch: fetchMock as unknown as typeof fetch,
    env,
  });
}

const prefix = BUDGET_KEY.slice(0, 12);

describe("per agent caps config", () => {
  it("rejects reserved object property names as agent ids", () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    for (const id of ["__proto__", "constructor", "prototype"]) {
      const text = '{"agents":{' + JSON.stringify(id) + ':{"maxPerCallKas":"1"}}}';
      expect(() => parseAgentCapsJson(text, "test")).toThrow(PolicyError);
      expect(() => loadAgentCapsConfig({ KASGATE_AGENT_CAPS: text }, ledgerPath)).toThrow(PolicyError);
      fs.writeFileSync(path.join(dir, "agent-caps.json"), text, { mode: 0o600 });
      expect(() => loadAgentCapsConfig({}, ledgerPath)).toThrow(PolicyError);
    }
    expect(parseAgentCapsJson('{"agents":{"research-agent":{"maxPerCallKas":"1"}}}', "test").agents.has("research-agent")).toBe(true);
  });

  it("keeps lhm.plugin.json in sync with the server version and tools", () => {
    const plugin = JSON.parse(fs.readFileSync(new URL("../lhm.plugin.json", import.meta.url), "utf8")) as {
      version: string;
      artifacts: { npm: { version: string } };
      tools: Array<{ name: string }>;
    };
    expect(plugin.version).toBe(SERVER_VERSION);
    expect(plugin.artifacts.npm.version).toBe(SERVER_VERSION);
    expect(plugin.tools).toHaveLength(10);
    expect(plugin.tools.map((t) => t.name)).toEqual(MCP_TOOLS.map((t) => t.name));
  });

  it("parses agents and default, and fails closed on invalid values", () => {
    const cfg = parseAgentCapsJson(JSON.stringify({ agents: { a1: { maxPerCallKas: "0.5", dailyLimitKas: "2" } }, default: { dailyLimitKas: "1" } }), "test");
    expect(cfg.agents.get("a1")?.maxPerCallSompi).toBe(50_000_000n);
    expect(cfg.defaultCaps?.dailyLimitSompi).toBe(100_000_000n);
    for (const bad of [
      "not json",
      "[]",
      JSON.stringify({ agents: { a: { maxPerCallKas: "0" } } }),
      JSON.stringify({ agents: { a: { maxPerCallKas: "-1" } } }),
      JSON.stringify({ agents: { a: { dailyLimitKas: "NaN" } } }),
      JSON.stringify({ agents: { a: { dailyLimitKas: "Infinity" } } }),
      JSON.stringify({ agents: { a: {} } }),
      JSON.stringify({ agents: { a: { maxPerCallKas: "1", extra: 1 } } }),
      JSON.stringify({ bogus: {} }),
      JSON.stringify({ agents: { [BUDGET_KEY]: { maxPerCallKas: "1" } } }),
    ]) {
      expect(() => parseAgentCapsJson(bad, "test")).toThrow(PolicyError);
    }
  });

  it("loads from file next to the ledger and rejects empty env", () => {
    const dir = makeTmpDir();
    fs.writeFileSync(path.join(dir, "agent-caps.json"), JSON.stringify({ agents: { treasury: { dailyLimitKas: "3" } } }), { mode: 0o600 });
    const cfg = loadAgentCapsConfig({}, path.join(dir, "spend-ledger.json"));
    expect(cfg.agents.get("treasury")?.dailyLimitSompi).toBe(300_000_000n);
    expect(() => loadAgentCapsConfig({ KASGATE_AGENT_CAPS: "" }, path.join(dir, "spend-ledger.json"))).toThrow(PolicyError);
    expect(() => loadAgentCapsConfig({ KASGATE_AGENT_CAPS_FILE: path.join(dir, "missing.json") }, path.join(dir, "spend-ledger.json"))).toThrow(PolicyError);
  });
});

describe("agent budget key per agent caps", () => {
  it("never sends the key on the probe, enforces per agent per call cap before paying", async () => {
    const dir = makeTmpDir();
    const seen: Seen[] = [];
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { [prefix]: { maxPerCallKas: "0.5" } } }) };
    const client = makeBudgetClient(dir, budgetFetch({ price: 60_000_000n, seen }), env);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/per call cap exceeded/);
    const paid = seen.filter((s) => s.url.includes("/p/"));
    expect(paid).toHaveLength(1);
    expect(paid[0]?.key).toBeNull();

    const seen2: Seen[] = [];
    const ok = makeBudgetClient(makeTmpDir(), budgetFetch({ price: 50_000_000n, seen: seen2 }), env);
    const res = await ok.callPaidEndpoint({ slug: "echo-api" });
    expect(res.status).toBe(200);
    const paid2 = seen2.filter((s) => s.url.includes("/p/"));
    expect(paid2.map((s) => s.key)).toEqual([null, BUDGET_KEY]);
  });

  it("tracks daily spend per budget key by sha256 id, enforces daily cap, rolls over at UTC midnight", async () => {
    const dir = makeTmpDir();
    let now = Date.parse("2026-12-30T23:50:00.000Z");
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { [agentBudgetKeyHash(BUDGET_KEY)]: { dailyLimitKas: "1" } } }) };
    const seen: Seen[] = [];
    const client = makeBudgetClient(dir, budgetFetch({ price: 40_000_000n, seen }), env, () => now);
    expect((await client.callPaidEndpoint({ slug: "echo-api" })).status).toBe(200);
    expect((await client.callPaidEndpoint({ slug: "echo-api" })).status).toBe(200);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/daily cap exceeded/);
    const ledgerText = fs.readFileSync(path.join(dir, "spend-ledger.json"), "utf8");
    expect(ledgerText).toContain(agentBudgetKeyHash(BUDGET_KEY));
    expect(ledgerText).not.toContain(BUDGET_KEY);
    expect(ledgerText).not.toContain('"state": "reserved"');
    now = Date.parse("2026-12-31T00:01:00.000Z");
    expect((await client.callPaidEndpoint({ slug: "echo-api" })).status).toBe(200);
  });

  it("releases the reservation when the gateway refuses with 4xx", async () => {
    const dir = makeTmpDir();
    const seen: Seen[] = [];
    const client = makeBudgetClient(
      dir,
      budgetFetch({
        price: 10_000_000n,
        seen,
        payStatus: 403,
        payBody: { error: "daily_limit_exceeded", code: "daily_limit_exceeded", daily_limit_sompi: 15000000, spent_today_sompi: 10000000 },
      }),
      { KASGATE_MAX_PER_CALL_KAS: "1" },
    );
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/reservation released/);
    expect(client.ledger.listEntries()).toHaveLength(0);
    const status = await client.getBudgetStatus();
    expect(status.serverLookup).toBe("available");
    expect((status.dailyCap as { source: string }).source).toBe("server");
    expect((status.dailyCap as { sompi: string }).sompi).toBe("15000000");
  });

  it("keeps the reservation when the paying request fails in transport", async () => {
    const dir = makeTmpDir();
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).includes("/api/agent-budgets/keys")) return new Response("{}", { status: 401 });
      if (new Headers(init?.headers).has(HEADER_AGENT_BUDGET_KEY)) throw new TypeError("fetch failed");
      return make402(10_000_000n);
    });
    const client = makeBudgetClient(dir, fetchMock, { KASGATE_MAX_PER_CALL_KAS: "1" });
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/fetch failed/);
    const entries = client.ledger.listEntries();
    expect(entries).toHaveLength(1);
    expect(entries[0]?.state).toBe("reserved");
  });

  it("applies the stricter server limit learned from a gateway refusal", async () => {
    const dir = makeTmpDir();
    const seen: Seen[] = [];
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { [prefix]: { maxPerCallKas: "1" } } }) };
    const fetchMock = budgetFetch({
      price: 30_000_000n,
      seen,
      payStatus: 403,
      payBody: { error: "per_call_limit_exceeded", code: "per_call_limit_exceeded", max_per_call_sompi: 20000000 },
    });
    const client = makeBudgetClient(dir, fetchMock, env);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/reservation released/);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow("per call cap exceeded (server)");
    expect(seen.filter((x) => x.key === BUDGET_KEY)).toHaveLength(1);
    const status = (await client.getBudgetStatus()) as Record<string, { source?: string; kas?: string }>;
    expect(status.perCallCap?.source).toBe("server");
    expect(status.perCallCap?.kas).toBe("0.2");
  });

  it("refuses agent budget key payments with only default wallet policy caps, and falls back to explicit local caps", async () => {
    const seen: Seen[] = [];
    const client = makeBudgetClient(makeTmpDir(), budgetFetch({ price: 10_000_000n, seen }), {});
    const status = (await client.getBudgetStatus()) as Record<string, unknown>;
    expect(status.serverLookup).toBe("unavailable");
    expect((status.perCallCap as { source: string }).source).toBe("local");
    expect(status.paymentBlockedReason).toMatch(/no explicit local spend cap is configured/);
    expect(status.paymentBlockedReason).not.toMatch(/could not be read/);
    for (const setting of [
      "KASGATE_AGENT_CAPS",
      "KASGATE_AGENT_CAPS_FILE",
      "KASGATE_MAX_PER_CALL_KAS",
      "KASGATE_MAX_PER_PAYMENT_KAS",
      "KASGATE_DAILY_LIMIT_KAS",
      "KASGATE_DAILY_CAP_KAS",
    ]) {
      expect(status.paymentBlockedReason).toContain(setting);
    }
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(
      "refusing to pay: " + String(status.paymentBlockedReason),
    );
    expect(seen.some((x) => x.key !== null)).toBe(false);
    expect(client.ledger.listEntries()).toHaveLength(0);

    for (const env of [
      { KASGATE_MAX_PER_CALL_KAS: "1" },
      { KASGATE_DAILY_LIMIT_KAS: "2" },
      { KASGATE_MAX_PER_PAYMENT_KAS: "1" },
      { KASGATE_DAILY_CAP_KAS: "2" },
      { KASGATE_AGENT_CAPS: JSON.stringify({ default: { dailyLimitKas: "2" } }) },
    ]) {
      const explicit = makeBudgetClient(makeTmpDir(), budgetFetch({ price: 10_000_000n, seen: [] }), env);
      expect((await explicit.getBudgetStatus()).paymentBlockedReason).toBeNull();
      expect((await explicit.callPaidEndpoint({ slug: "echo-api" })).status).toBe(200);
    }
  });

  it("sends the agent budget key only on the paying request and never calls the merchant key list", async () => {
    const seen: Seen[] = [];
    const client = makeBudgetClient(makeTmpDir(), budgetFetch({ price: 10_000_000n, seen }), { KASGATE_DAILY_LIMIT_KAS: "2" });
    await client.getBudgetStatus();
    await client.quoteEndpoint({ slug: "echo-api" });
    await client.callPaidEndpoint({ slug: "echo-api" });
    expect(seen.some((x) => x.url.includes("/api/agent-budgets"))).toBe(false);
    expect(seen.filter((x) => x.key !== null)).toEqual([{ url: GW + "/p/echo-api", key: BUDGET_KEY }]);
  });

  it("prevents two concurrent calls from overspending the daily cap", async () => {
    const dir = makeTmpDir();
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ default: { dailyLimitKas: "1" } }) };
    const seenA: Seen[] = [];
    const seenB: Seen[] = [];
    const a = makeBudgetClient(dir, budgetFetch({ price: 60_000_000n, seen: seenA, delayMs: 50 }), env);
    const b = makeBudgetClient(dir, budgetFetch({ price: 60_000_000n, seen: seenB, delayMs: 50 }), env);
    const results = await Promise.allSettled([
      a.callPaidEndpoint({ slug: "echo-api" }),
      b.callPaidEndpoint({ slug: "echo-api" }),
    ]);
    expect(results.filter((r) => r.status === "fulfilled")).toHaveLength(1);
    expect(results.filter((r) => r.status === "rejected")).toHaveLength(1);
    const keyed = [...seenA, ...seenB].filter((s) => s.key === BUDGET_KEY && s.url.includes("/p/"));
    expect(keyed).toHaveLength(1);
  });

  it("budget_status tool reports caps without secrets", async () => {
    const dir = makeTmpDir();
    const seen: Seen[] = [];
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { [prefix]: { maxPerCallKas: "0.3", dailyLimitKas: "2" } } }) };
    const client = makeBudgetClient(dir, budgetFetch({ price: 10_000_000n, seen }), env);
    await client.callPaidEndpoint({ slug: "echo-api" });
    const server = new McpStdioServer(client);
    const resp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 7,
      method: "tools/call",
      params: { name: "budget_status", arguments: {} },
    });
    const text = JSON.stringify(resp);
    expect(text).toContain("agent-budget-key");
    expect(text).toContain(agentBudgetKeyHash(BUDGET_KEY));
    expect(text).not.toContain(BUDGET_KEY);
    expect(text).not.toContain("66".repeat(32));
    const status = (await client.getBudgetStatus()) as Record<string, unknown>;
    expect(status.spentTodaySompi).toBe("10000000");
    expect(status.reservedSompi).toBe("0");
    expect((status.dailyCap as { kas: string }).kas).toBe("2");
    expect(status.remainingSompi).toBe("190000000");
  });
});

function receipt(status: unknown): string {
  return Buffer.from(
    JSON.stringify({
      debitId: "11111111-1111-4111-8111-111111111111",
      nonce: "11111111111141118111111111111111",
      amountSompi: "40000000",
      balanceSompi: "1000000000",
      status,
    }),
  ).toString("base64");
}

describe("agent budget key receipt settlement", () => {
  const env = { KASGATE_AGENT_CAPS: JSON.stringify({ default: { dailyLimitKas: "1" } }) };

  function setup(responses: Array<{ status: number; body: unknown; receipt?: string }>, lookup?: () => Promise<unknown>) {
    let calls = 0;
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (!new Headers(init?.headers).has(HEADER_AGENT_BUDGET_KEY)) return make402(40_000_000n);
      const r = responses[Math.min(calls, responses.length - 1)]!;
      calls += 1;
      return new Response(JSON.stringify(r.body), {
        status: r.status,
        headers: {
          "Content-Type": "application/json",
          ...(r.receipt !== undefined ? { "X-KasGate-Prepaid-Receipt": r.receipt } : {}),
        },
      });
    });
    const client = new KasGateAgentClient({
      key: KaspaAgentKey.fromHex("66".repeat(32), "testnet-10"),
      policy: resolveEffectivePolicy(defaultPolicy(), env),
      ledger: new SpendLedger(path.join(makeTmpDir(), "spend-ledger.json")),
      agentBudgetKey: BUDGET_KEY,
      gatewayUrl: GW,
      fetch: fetchMock as unknown as typeof fetch,
      env,
      ...(lookup ? { agentBudgetSelfLimitsLookup: lookup } : {}),
    });
    return { client, calls: () => calls };
  }

  const committedCases: Array<[string, string | undefined, unknown]> = [
    ["upstream 404 with a debited receipt", receipt("debited"), { error: "not_found" }],
    ["missing receipt", undefined, { error: "not_found" }],
    ["unparseable receipt", "%%%not-base64", { error: "not_found" }],
    ["unclear receipt status", receipt("unknown"), { error: "not_found" }],
    ["receipt without the required fields", Buffer.from(JSON.stringify({ status: "refunded" })).toString("base64"), { error: "not_found" }],
    ["debited receipt with a body imitating a gateway refusal", receipt("debited"), { error: "invalid_agent_key", code: "invalid_agent_key" }],
    ["unparseable receipt with a body imitating a gateway refusal", "!!!", { error: "invalid_agent_key", code: "invalid_agent_key" }],
  ];

  for (const [name, rcpt, body] of committedCases) {
    it("commits and enforces the daily cap for " + name, async () => {
      const { client, calls } = setup([{ status: 404, body, ...(rcpt !== undefined ? { receipt: rcpt } : {}) }]);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/spend recorded/);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/spend recorded/);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/daily cap exceeded/);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/daily cap exceeded/);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/daily cap exceeded/);
      expect(calls()).toBe(2);
      const entries = client.ledger.listEntries();
      expect(entries).toHaveLength(2);
      expect(entries.every((e) => e.state === undefined && e.amountSompi === "40000000")).toBe(true);
      const status = await client.getBudgetStatus();
      expect(status.spentTodaySompi).toBe("80000000");
      expect(status.reservedSompi).toBe("0");
    });
  }

  const refusals: Array<[number, string]> = [
    [401, "invalid_agent_key"],
    [401, "agent_key_revoked"],
    [401, "agent_key_expired"],
    [403, "endpoint_not_allowed"],
    [403, "per_call_limit_exceeded"],
    [403, "daily_limit_exceeded"],
    [403, "total_limit_exceeded"],
    [403, "insufficient_prepaid_balance"],
  ];
  for (const [status, code] of refusals) {
    it("releases the reservation for a pre debit gateway refusal: " + code, async () => {
      const { client, calls } = setup([
        {
          status,
          body: {
            error: code,
            code,
            message: "refused",
            ...(code === "per_call_limit_exceeded" ? { max_per_call_sompi: 30000000 } : {}),
            ...(code === "daily_limit_exceeded" ? { daily_limit_sompi: 50000000, spent_today_sompi: 20000000 } : {}),
            ...(code === "total_limit_exceeded" ? { total_limit_sompi: 50000000, spent_total_sompi: 20000000 } : {}),
          },
        },
      ]);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/reservation released/);
      expect(calls()).toBe(1);
      expect(client.ledger.listEntries()).toHaveLength(0);
    });
  }

  it("commits an imitation of a gateway refusal returned with a different status", async () => {
    const { client } = setup([{ status: 404, body: { error: "invalid_agent_key", code: "invalid_agent_key" } }]);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/spend recorded/);
    expect(client.ledger.listEntries()).toHaveLength(1);
  });

  it("releases a 4xx only when a valid receipt says refunded", async () => {
    const { client } = setup([{ status: 409, body: { error: "conflict" }, receipt: receipt("refunded") }]);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/reservation released/);
    expect(client.ledger.listEntries()).toHaveLength(0);
  });

  it("only tightens learned server caps", async () => {
    const daily = (limit: number) => ({
      status: 403,
      body: { error: "daily_limit_exceeded", code: "daily_limit_exceeded", daily_limit_sompi: limit, spent_today_sompi: 0 },
    });
    const perCall = (limit: number) => ({
      status: 403,
      body: { error: "per_call_limit_exceeded", code: "per_call_limit_exceeded", max_per_call_sompi: limit },
    });
    const { client } = setup([daily(90000000), perCall(70000000), daily(95000000), perCall(80000000), daily(60000000)]);
    for (let i = 0; i < 4; i++) {
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/reservation released/);
    }
    let status = await client.getBudgetStatus();
    expect((status.serverLimits as Record<string, unknown>).dailyLimitSompi).toBe("90000000");
    expect((status.serverLimits as Record<string, unknown>).maxPerCallSompi).toBe("70000000");
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/reservation released/);
    status = await client.getBudgetStatus();
    expect((status.serverLimits as Record<string, unknown>).dailyLimitSompi).toBe("60000000");
    expect((status.serverLimits as Record<string, unknown>).maxPerCallSompi).toBe("70000000");
  });

  for (const bad of [-1, 1.5, "abc", null]) {
    it("blocks further payments after malformed server limits: " + JSON.stringify(bad), async () => {
      const { client, calls } = setup([
        { status: 403, body: { error: "daily_limit_exceeded", code: "daily_limit_exceeded", daily_limit_sompi: bad } },
        { status: 200, body: { ok: true } },
      ]);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/malformed server agent budget limits/);
      await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/malformed server agent budget limits/);
      await expect(client.getBudgetStatus()).rejects.toThrow(/malformed server agent budget limits/);
      expect(calls()).toBe(1);
    });
  }

  it("uses the future self limits hook and refuses to pay before sending when its limits are malformed", async () => {
    const good = setup([{ status: 200, body: { ok: true } }], async () => ({
      key_prefix: prefix,
      status: "active",
      max_per_call_sompi: 20000000,
      daily_limit_sompi: 100000000,
    }));
    await expect(good.client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow("per call cap exceeded (server)");
    expect(good.calls()).toBe(0);

    for (const bad of [-5, 0.5, "NaN"]) {
      const t = setup([{ status: 200, body: { ok: true } }], async () => ({
        key_prefix: prefix,
        status: "active",
        max_per_call_sompi: bad,
        daily_limit_sompi: 100000000,
      }));
      await expect(t.client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/malformed/);
      expect(t.calls()).toBe(0);
      expect(t.client.ledger.listEntries()).toHaveLength(0);
    }
  });
});

describe("agent caps file startup handling", () => {
  it("treats an empty KASGATE_AGENT_CAPS_FILE as unset and shows only the file name in errors", () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    fs.writeFileSync(path.join(dir, "agent-caps.json"), JSON.stringify({ default: { dailyLimitKas: "3" } }), { mode: 0o600 });
    expect(loadAgentCapsConfig({ KASGATE_AGENT_CAPS_FILE: "" }, ledgerPath).defaultCaps?.dailyLimitSompi).toBe(300_000_000n);

    const missing = path.join(dir, "missing-caps.json");
    const insecure = path.join(dir, "insecure-caps.json");
    fs.writeFileSync(insecure, JSON.stringify({ default: { dailyLimitKas: "1" } }), { mode: 0o644 });
    fs.chmodSync(insecure, 0o644);
    const invalid = path.join(dir, "invalid-caps.json");
    fs.writeFileSync(invalid, "not json", { mode: 0o600 });
    for (const file of [missing, insecure, invalid]) {
      let message = "";
      try {
        loadAgentCapsConfig({ KASGATE_AGENT_CAPS_FILE: file }, ledgerPath);
      } catch (err) {
        message = err instanceof Error ? err.message : String(err);
      }
      expect(message).toContain(path.basename(file));
      expect(message).not.toContain(dir);
    }
  });

  it("merges env and file caps per field, stricter value winning", () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    fs.writeFileSync(
      path.join(dir, "agent-caps.json"),
      JSON.stringify({ agents: { a: { maxPerCallKas: "2", dailyLimitKas: "3" } } }),
      { mode: 0o600 },
    );
    const cfg = loadAgentCapsConfig(
      { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { a: { maxPerCallKas: "1", dailyLimitKas: "4" } } }) },
      ledgerPath,
    );
    expect(cfg.agents.get("a")).toEqual({ maxPerCallSompi: 100_000_000n, dailyLimitSompi: 300_000_000n });
  });
});

describe("local agent sub key and treasury per agent caps", () => {
  it("enforces a per agent daily cap for the treasury scope before signing", async () => {
    const dir = makeTmpDir();
    const signer = vi.fn(async () => ({ rail: "x402" as const, headers: { "PAYMENT-SIGNATURE": "sig" }, txid: "aa".repeat(32) }));
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (new Headers(init?.headers).has("PAYMENT-SIGNATURE")) {
        return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return make402(60_000_000n);
    });
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { treasury: { dailyLimitKas: "1" } } }) };
    const client = new KasGateAgentClient({
      key: KaspaAgentKey.fromHex("77".repeat(32), "testnet-10"),
      policy: resolveEffectivePolicy(defaultPolicy(), env),
      ledger: new SpendLedger(path.join(dir, "spend-ledger.json")),
      gatewayUrl: GW,
      fetch: fetchMock as unknown as typeof fetch,
      paymentProvider: signer,
      env,
    });
    expect((await client.callPaidEndpoint({ slug: "echo-api" })).status).toBe(200);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/agent daily cap exceeded/);
    expect(signer).toHaveBeenCalledTimes(1);
    const status = (await client.getBudgetStatus()) as Record<string, unknown>;
    expect((status.agent as { kind: string }).kind).toBe("treasury-wallet");
    expect(status.serverLookup).toBe("not_applicable");
  });
});

describe("version", () => {
  it("is 0.1.7", () => {
    expect(SERVER_VERSION).toBe("0.1.7");
  });
});
