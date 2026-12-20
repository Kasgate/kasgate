import assert from "node:assert/strict";
import test from "node:test";
import {
  formatNumericSompiAsKas,
  MAX_CHECK_ERROR_CHARS,
  offlineHealthFeed,
  parsePublicHealthFeed,
  spendUtilizationPct,
} from "./gatekeeper.ts";

// Mirrors lib/config.ts: unset defaults to kaspa:testnet-10; anything not containing "testnet" is kaspa:mainnet.
const CONFIGURED_NETWORK = (process.env.NEXT_PUBLIC_KASPA_NETWORK ?? "kaspa:testnet-10").trim().toLowerCase().includes("testnet")
  ? "kaspa:testnet-10"
  : "kaspa:mainnet";

const VALID_FEED = {
  status: "healthy",
  network: "kaspa:testnet-10",
  updated_at: "2026-12-11T08:00:00Z",
  canary_interval_seconds: 60,
  uptime_24h_pct: 99.85,
  spend_today_sompi: 240_000_000,
  daily_cap_sompi: 1_000_000_000,
  last_24h_runs: 1440,
  checks: [
    {
      target: "/v1/gatekeeper/l1/network",
      kind: "l1",
      ok: true,
      latency_ms: 142,
      status_code: 200,
      payment_mode: "on_chain",
      amount_sompi: 60_000_000,
      checked_at: "2026-12-11T07:59:30Z",
      error: null,
    },
  ],
};

test("offlineHealthFeed matches the PublicHealthFeed contract", () => {
  const fixed = new Date("2026-12-11T08:00:00.000Z");
  const feed = offlineHealthFeed(fixed);
  assert.equal(feed.status, "offline");
  assert.equal(feed.network, CONFIGURED_NETWORK);
  assert.equal(feed.updated_at, "2026-12-11T08:00:00.000Z");
  assert.equal(feed.uptime_24h_pct, 0);
  assert.equal(feed.spend_today_sompi, 0);
  assert.equal(feed.daily_cap_sompi, 0);
  assert.equal(feed.last_24h_runs, 0);
  assert.deepEqual(feed.checks, []);
  assert.deepEqual(parsePublicHealthFeed(feed), feed);
});

test("parsePublicHealthFeed accepts a valid feed, normalizes fields, and truncates long errors", () => {
  const longError = "e".repeat(MAX_CHECK_ERROR_CHARS + 50);
  const parsed = parsePublicHealthFeed({
    ...VALID_FEED,
    checks: [{ ...VALID_FEED.checks[0], ok: false, status_code: 502, error: longError }],
  });
  assert.ok(parsed);
  assert.equal(parsed.status, "healthy");
  assert.equal(parsed.uptime_24h_pct, 99.85);
  assert.equal(parsed.checks.length, 1);
  assert.equal(parsed.checks[0].target, "/v1/gatekeeper/l1/network");
  assert.equal(parsed.checks[0].error.length, MAX_CHECK_ERROR_CHARS);
  assert.ok(parsed.checks[0].error.endsWith("…"));
});

test("parsePublicHealthFeed accepts kaspa:testnet-10 and kaspa:mainnet and preserves the reported network", () => {
  const testnet = parsePublicHealthFeed({ ...VALID_FEED, network: "kaspa:testnet-10" });
  assert.ok(testnet);
  assert.equal(testnet.network, "kaspa:testnet-10");
  const mainnet = parsePublicHealthFeed({ ...VALID_FEED, network: "kaspa:mainnet" });
  assert.ok(mainnet);
  assert.equal(mainnet.network, "kaspa:mainnet");
  assert.deepEqual({ ...mainnet, network: "kaspa:testnet-10" }, testnet);
});

test("offlineHealthFeed reports the configured network", () => {
  const fixed = new Date("2026-12-11T08:00:00.000Z");
  assert.equal(offlineHealthFeed(fixed, "kaspa:mainnet").network, "kaspa:mainnet");
  assert.equal(offlineHealthFeed(fixed, "kaspa:testnet-10").network, "kaspa:testnet-10");
  // Default follows NEXT_PUBLIC_KASPA_NETWORK, which is unset in the test run and defaults to kaspa:testnet-10.
  assert.equal(offlineHealthFeed(fixed).network, CONFIGURED_NETWORK);
  assert.deepEqual(parsePublicHealthFeed(offlineHealthFeed(fixed, "kaspa:mainnet")), offlineHealthFeed(fixed, "kaspa:mainnet"));
});

test("parsePublicHealthFeed rejects unknown networks, unknown status, or malformed checks", () => {
  assert.equal(parsePublicHealthFeed(null), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, network: "kaspa:devnet" }), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, network: "mainnet" }), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, network: "KASPA:MAINNET" }), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, network: undefined }), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, network: 1 }), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, status: "unknown" }), null);
  assert.equal(parsePublicHealthFeed({ ...VALID_FEED, spend_today_sompi: -1 }), null);
  assert.equal(
    parsePublicHealthFeed({
      ...VALID_FEED,
      checks: [
        {
          target: "",
          kind: "l1",
          ok: true,
          latency_ms: 10,
          status_code: 200,
          payment_mode: "channel_voucher",
          amount_sompi: 0,
          checked_at: "2026-12-11T08:00:00Z",
        },
      ],
    }),
    null,
  );
});

test("spendUtilizationPct and formatNumericSompiAsKas handle edge cases", () => {
  assert.equal(spendUtilizationPct(240_000_000, 1_000_000_000), 24);
  assert.equal(spendUtilizationPct(1_500_000_000, 1_000_000_000), 100);
  assert.equal(spendUtilizationPct(100, 0), 0);
  assert.equal(formatNumericSompiAsKas(60_000_000), "0.60");
  assert.equal(formatNumericSompiAsKas(0), "0.00");
  assert.equal(formatNumericSompiAsKas(-5), "0.00");
});
