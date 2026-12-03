import { describe, expect, it, vi } from "vitest";
import {
  discover,
  parseCatalogPage,
  parseReputation,
  type CatalogEndpoint,
  type Reputation,
} from "../src/catalog.js";
import { ConfigurationError, ProtocolMismatchError } from "../src/errors.js";
import { jsonResponse } from "./helpers.js";

const UPDATED = "2026-12-03T09:00:00.000Z";

function reputation(score: number | null, overrides: Partial<Reputation> = {}): Reputation {
  return {
    score,
    success_rate: score === null ? null : 0.95,
    paid_calls_30d: score === null ? 0 : 40,
    distinct_payers_30d: score === null ? 0 : 8,
    tenure_days: score === null ? 0 : 30,
    updated_at: UPDATED,
    ...overrides,
  };
}

function item(slug: string, score: number | null, includeReputation = true): Record<string, unknown> {
  const body: Record<string, unknown> = {
    slug,
    name: slug,
    description: "desc",
    methods: ["GET"],
    price_sompi: 60_000_000,
    network: "kaspa:testnet-10",
    schemes: ["kaspa-exact-v1"],
    paid_url: `http://gateway.test/p/${slug}`,
    input_schema: null,
  };
  if (includeReputation) body.reputation = reputation(score);
  return body;
}

const ITEMS = [
  item("high", 90),
  item("exact", 50),
  item("low", 49),
  item("newbie", null),
  item("missing", null, false),
];

function page(items: Record<string, unknown>[]) {
  return {
    catalog_version: 1,
    x402_version: 2,
    scheme: "kaspa-exact-v1",
    asset: "KAS",
    network: "kaspa:testnet-10",
    gateway_base_url: "http://gateway.test",
    items,
    next_cursor: null,
    limit: 50,
  };
}

function slugs(entries: CatalogEndpoint[]): string[] {
  return entries.map((entry) => entry.slug);
}

describe("reputation models", () => {
  it("treats a null score as a new seller", () => {
    const parsed = parseReputation(reputation(null));
    expect(parsed.score).toBeNull();
    expect(parsed.paid_calls_30d).toBe(0);
  });

  it("rejects an out-of-range score", () => {
    expect(() => parseReputation(reputation(101))).toThrow(ProtocolMismatchError);
    expect(() => parseReputation(reputation(-1))).toThrow(ProtocolMismatchError);
  });
});

describe("discover minScore", () => {
  it("includes scores above and equal to the threshold, excludes below and null", async () => {
    const seen: string[] = [];
    const fetchImpl = vi.fn(async (input: string) => {
      seen.push(input);
      return jsonResponse(200, page(ITEMS));
    });
    const found = await discover("http://gateway.test", { minScore: 50, fetch: fetchImpl });
    expect(slugs(found.items)).toEqual(["high", "exact"]);
    expect(seen[0]).toContain("min_score=50");
  });

  it("includes null and missing reputation when minScore is omitted", async () => {
    const seen: string[] = [];
    const fetchImpl = vi.fn(async (input: string) => {
      seen.push(input);
      return jsonResponse(200, page(ITEMS));
    });
    const found = await discover("http://gateway.test", { fetch: fetchImpl });
    expect(slugs(found.items)).toEqual(["high", "exact", "low", "newbie", "missing"]);
    expect(seen[0]).not.toContain("min_score=");
  });

  it("rejects an invalid minScore before calling the gateway", async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(200, page(ITEMS)));
    for (const bad of [101, -1, 50.5, Number.NaN]) {
      await expect(discover("http://gateway.test", { minScore: bad, fetch: fetchImpl })).rejects.toThrow(
        ConfigurationError,
      );
    }
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});

describe("success_rate range", () => {
  it("accepts a 0-1 fraction or null and rejects values outside", () => {
    expect(parseReputation(reputation(80, { success_rate: 0 })).success_rate).toBe(0);
    expect(parseReputation(reputation(80, { success_rate: 1 })).success_rate).toBe(1);
    expect(parseReputation(reputation(80, { success_rate: 0.5 })).success_rate).toBe(0.5);
    expect(parseReputation(reputation(null, { success_rate: null })).success_rate).toBeNull();
    expect(() => parseReputation(reputation(80, { success_rate: -0.01 }))).toThrow(ProtocolMismatchError);
    expect(() => parseReputation(reputation(80, { success_rate: 1.01 }))).toThrow(ProtocolMismatchError);
  });
});

describe("PR #30 catalog payload", () => {
  it("parses category, agent_roles, seller and reputation and ignores unknown fields", () => {
    const scored = reputation(72, { success_rate: 1, paid_calls_30d: 20, distinct_payers_30d: 5, tenure_days: 12 });
    const parsed = parseCatalogPage({
      catalog_version: 1,
      x402_version: 2,
      scheme: "kaspa-exact-v1",
      asset: "KAS",
      network: "kaspa:testnet-10",
      gateway_base_url: "http://gateway.test",
      items: [
        {
          slug: "weather",
          name: "Weather",
          description: "forecasts",
          category: "dev-tools",
          agent_roles: ["coding", "data"],
          pricing_mode: "flat",
          unit: null,
          price_per_unit_kas: null,
          max_units_per_call: null,
          methods: ["GET"],
          price_currency: "KAS",
          price_sompi: 60_000_000,
          price_kas: "0.6",
          price_usd_micros: null,
          price_usd: null,
          network: "kaspa:testnet-10",
          schemes: ["kaspa-exact-v1"],
          paid_url: "http://gateway.test/p/weather",
          input_schema: null,
          prepaid_only: false,
          free_trial_calls: 0,
          reputation: { ...scored, computed_from: "job" },
          seller: { display_name: "Acme", reputation: scored, merchant_id: "ignored" },
          upstream_url: "https://secret.example",
        },
      ],
      next_cursor: null,
      limit: 50,
      receipt_signing_pubkey: "ab".repeat(32),
      receipt_signing_pubkeys: [],
      treasury: "hidden",
    });
    const item = parsed.items[0];
    expect(item).toBeDefined();
    expect(item!.category).toBe("dev-tools");
    expect(item!.agent_roles).toEqual(["coding", "data"]);
    expect(item!.reputation?.score).toBe(72);
    expect(item!.reputation?.success_rate).toBe(1);
    expect(item!.seller?.display_name).toBe("Acme");
    expect(item!.seller?.reputation.score).toBe(72);
    expect(item!).not.toHaveProperty("upstream_url");
    expect(item!).not.toHaveProperty("pricing_mode");
    expect(parsed).not.toHaveProperty("treasury");
    expect(parsed).not.toHaveProperty("receipt_signing_pubkey");
  });
});
