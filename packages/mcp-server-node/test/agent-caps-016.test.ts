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
      {},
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
    const client = makeBudgetClient(dir, fetchMock, {});
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/fetch failed/);
    const entries = client.ledger.listEntries();
    expect(entries).toHaveLength(1);
    expect(entries[0]?.state).toBe("reserved");
  });

  it("applies the stricter server limit when the gateway returns the key list", async () => {
    const dir = makeTmpDir();
    const seen: Seen[] = [];
    const serverList = {
      keys: [
        {
          key_prefix: prefix,
          status: "active",
          max_per_call_sompi: 20000000,
          daily_limit_sompi: 100000000,
          total_limit_sompi: 1000000000,
          spent_today_sompi: 0,
          spent_total_sompi: 0,
        },
      ],
    };
    const env = { KASGATE_AGENT_CAPS: JSON.stringify({ agents: { [prefix]: { maxPerCallKas: "1" } } }) };
    const client = makeBudgetClient(dir, budgetFetch({ price: 30_000_000n, seen, serverList }), env);
    await expect(client.callPaidEndpoint({ slug: "echo-api" })).rejects.toThrow(/per call cap exceeded \(server\)/);
    const status = (await client.getBudgetStatus()) as Record<string, { source?: string; kas?: string }>;
    expect(status.perCallCap?.source).toBe("server");
    expect(status.perCallCap?.kas).toBe("0.2");
  });

  it("falls back to local wallet policy caps when the server lookup fails", async () => {
    const dir = makeTmpDir();
    const seen: Seen[] = [];
    const client = makeBudgetClient(dir, budgetFetch({ price: 10_000_000n, seen }), {});
    const status = (await client.getBudgetStatus()) as Record<string, unknown>;
    expect(status.serverLookup).toBe("unavailable");
    expect((status.perCallCap as { source: string }).source).toBe("local");
    expect(status.paymentBlockedReason).toBeNull();
    expect((await client.callPaidEndpoint({ slug: "echo-api" })).status).toBe(200);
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
  it("is 0.1.6", () => {
    expect(SERVER_VERSION).toBe("0.1.6");
  });
});
