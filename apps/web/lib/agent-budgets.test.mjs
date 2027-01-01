import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  buildAgentBudgetEnvSnippet,
  displayStatus,
  isAgentBudgetKeyId,
  kasInputToSompi,
  parseEndpointSlugs,
  parseSompiCap,
  sompiToKasExact,
  formatSompiAsKas,
  spendPercent,
  validateCapOrdering,
  validateCreateBody,
  validateExpiresAt,
  validateLabel,
} from "./agent-budgets.ts";
import { PUBLIC_ROUTES, llmsTxt } from "./seo.ts";

const root = fileURLToPath(new URL("..", import.meta.url));

test("kasInputToSompi converts exactly without float drift", () => {
  assert.equal(kasInputToSompi("1"), 100_000_000n);
  assert.equal(kasInputToSompi("0.1"), 10_000_000n);
  assert.equal(kasInputToSompi("0.2"), 20_000_000n);
  assert.equal(kasInputToSompi("0.3"), 30_000_000n);
  assert.equal(kasInputToSompi("0.00000001"), 1n);
  assert.equal(kasInputToSompi(".5"), 50_000_000n);
  assert.equal(kasInputToSompi("1."), 100_000_000n);
  assert.equal(kasInputToSompi(" 2.5 "), 250_000_000n);
  assert.equal(kasInputToSompi("1,000.5"), 100_050_000_000n);
  assert.equal(kasInputToSompi("1 000"), 100_000_000_000n);
  assert.equal(kasInputToSompi("4.35"), 435_000_000n);
  assert.equal(kasInputToSompi(0.29), 29_000_000n);
  assert.equal(kasInputToSompi("90071992.54740991"), 9_007_199_254_740_991n);
});

test("kasInputToSompi rejects invalid, zero, negative, over precise, and oversized values", () => {
  for (const bad of ["", " ", "0", "0.0", "-1", "abc", "1e3", "0.000000001", "1.2.3", "1,00", "1,0000", ".", "90071992.54740992", null, undefined, {}]) {
    assert.equal(kasInputToSompi(bad), null, "expected null for " + JSON.stringify(bad));
  }
});

test("sompi to KAS round trips exactly", () => {
  for (const kas of ["1", "0.1", "0.3", "4.35", "1234.5678", "0.00000001", "1000000"]) {
    const sompi = kasInputToSompi(kas);
    assert.ok(sompi !== null);
    assert.equal(kasInputToSompi(sompiToKasExact(sompi)), sompi, kas);
  }
  assert.equal(sompiToKasExact(60_000_000n), "0.6");
  assert.equal(formatSompiAsKas(60_000_000n), "0.60");
  assert.equal(formatSompiAsKas("123456789012"), "1,234.56789012");
  assert.equal(formatSompiAsKas(null), "0.00");
});

test("isAgentBudgetKeyId accepts canonical UUIDs only", () => {
  assert.equal(isAgentBudgetKeyId("3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b"), true);
  assert.equal(isAgentBudgetKeyId("3F9A1C82-7B4D-4E91-A210-6C5D8E9F0A1B"), true);
  for (const bad of ["", "not-a-uuid", "../keys", "..%2F..%2Fadmin", "3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b/revoke", " 3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b", "3f9a1c827b4d4e91a2106c5d8e9f0a1b", null, 5]) {
    assert.equal(isAgentBudgetKeyId(bad), false, "expected false for " + JSON.stringify(bad));
  }
});

test("parseSompiCap and cap ordering", () => {
  assert.deepEqual(parseSompiCap(100, "x"), { ok: true, value: 100n });
  assert.deepEqual(parseSompiCap("250", "x"), { ok: true, value: 250n });
  for (const bad of [0, -5, 1.5, "1.5", "-1", "", null, undefined, true, 2 ** 53, "9".repeat(17)]) {
    assert.equal(parseSompiCap(bad, "x").ok, false, "expected failure for " + JSON.stringify(bad));
  }
  assert.equal(validateCapOrdering(1n, 2n, 3n).ok, true);
  assert.equal(validateCapOrdering(2n, 2n, 2n).ok, true);
  assert.equal(validateCapOrdering(3n, 2n, 3n).ok, false);
  assert.equal(validateCapOrdering(1n, 4n, 3n).ok, false);
});

test("validateLabel trims and bounds length", () => {
  assert.deepEqual(validateLabel("  Agent one  "), { ok: true, value: "Agent one" });
  assert.equal(validateLabel("").ok, false);
  assert.equal(validateLabel("   ").ok, false);
  assert.equal(validateLabel(42).ok, false);
  assert.equal(validateLabel("a".repeat(120)).ok, true);
  assert.equal(validateLabel("a".repeat(121)).ok, false);
});

test("parseEndpointSlugs splits, trims, lowercases and dedupes", () => {
  assert.deepEqual(parseEndpointSlugs("kaspa-utxos, Kaspa-Tx-Decode  url-screenshot\nkaspa-utxos"), {
    ok: true,
    value: ["kaspa-utxos", "kaspa-tx-decode", "url-screenshot"],
  });
  assert.deepEqual(parseEndpointSlugs(["a-b", " a-b ", "c"]), { ok: true, value: ["a-b", "c"] });
  assert.deepEqual(parseEndpointSlugs(undefined), { ok: true, value: [] });
  assert.deepEqual(parseEndpointSlugs(""), { ok: true, value: [] });
  assert.equal(parseEndpointSlugs("bad/slug").ok, false);
  assert.equal(parseEndpointSlugs("../x").ok, false);
  assert.equal(parseEndpointSlugs([1]).ok, false);
  assert.equal(parseEndpointSlugs({}).ok, false);
  assert.equal(parseEndpointSlugs(Array.from({ length: 51 }, (_, i) => "s" + i)).ok, false);
});

test("validateExpiresAt requires ISO 8601 with timezone in the future", () => {
  const now = Date.parse("2026-12-25T00:00:00Z");
  assert.deepEqual(validateExpiresAt(null, now), { ok: true, value: null });
  assert.deepEqual(validateExpiresAt(undefined, now), { ok: true, value: null });
  assert.deepEqual(validateExpiresAt("", now), { ok: true, value: null });
  assert.deepEqual(validateExpiresAt("2027-01-01T00:00:00Z", now), { ok: true, value: "2027-01-01T00:00:00.000Z" });
  assert.deepEqual(validateExpiresAt("2027-01-01T07:00:00+07:00", now), { ok: true, value: "2027-01-01T00:00:00.000Z" });
  for (const bad of ["2026-01-01T00:00:00Z", "2027-01-01", "2027-01-01T00:00:00", "tomorrow", 123, "2027-13-01T00:00:00Z"]) {
    assert.equal(validateExpiresAt(bad, now).ok, false, "expected failure for " + JSON.stringify(bad));
  }
});

test("validateCreateBody builds a clean payload", () => {
  const now = Date.parse("2026-12-25T00:00:00Z");
  const ok = validateCreateBody(
    {
      label: " Research agent ",
      max_per_call_sompi: 50_000_000,
      daily_limit_sompi: "500000000",
      total_limit_sompi: 5_000_000_000,
      allowed_endpoint_slugs: ["Kaspa-Utxos", "kaspa-utxos"],
      expires_at: "2027-01-01T00:00:00Z",
    },
    now,
  );
  assert.deepEqual(ok, {
    ok: true,
    value: {
      label: "Research agent",
      max_per_call_sompi: 50_000_000,
      daily_limit_sompi: 500_000_000,
      total_limit_sompi: 5_000_000_000,
      allowed_endpoint_slugs: ["kaspa-utxos"],
      expires_at: "2027-01-01T00:00:00.000Z",
    },
  });
  const noSlugs = validateCreateBody({ label: "a", max_per_call_sompi: 1, daily_limit_sompi: 1, total_limit_sompi: 1 }, now);
  assert.equal(noSlugs.ok, true);
  if (noSlugs.ok) {
    assert.equal("allowed_endpoint_slugs" in noSlugs.value, false);
    assert.equal(noSlugs.value.expires_at, null);
  }
  assert.equal(validateCreateBody({ label: "a", max_per_call_sompi: 10, daily_limit_sompi: 5, total_limit_sompi: 20 }, now).ok, false);
  assert.equal(validateCreateBody({ label: "", max_per_call_sompi: 1, daily_limit_sompi: 5, total_limit_sompi: 20 }, now).ok, false);
});

test("spendPercent clamps and handles bad input", () => {
  assert.equal(spendPercent(0, 100), 0);
  assert.equal(spendPercent(25, 100), 25);
  assert.equal(spendPercent(1, 3), 33.3);
  assert.equal(spendPercent(150, 100), 100);
  assert.equal(spendPercent("30000000", "60000000"), 50);
  assert.equal(spendPercent(10, 0), 0);
  assert.equal(spendPercent(null, undefined), 0);
  assert.equal(spendPercent(-5, 100), 0);
});

test("displayStatus resolves revoked, expired and active", () => {
  const now = Date.parse("2026-12-25T00:00:00Z");
  assert.equal(displayStatus({ status: "active", expires_at: null }, now), "active");
  assert.equal(displayStatus({ status: "revoked", expires_at: "2020-01-01T00:00:00Z" }, now), "revoked");
  assert.equal(displayStatus({ status: "expired", expires_at: null }, now), "expired");
  assert.equal(displayStatus({ status: "active", expires_at: "2026-12-01T00:00:00Z" }, now), "expired");
  assert.equal(displayStatus({ status: "active", expires_at: "2027-12-01T00:00:00Z" }, now), "active");
});

test("env snippet includes budget key and local caps", () => {
  const s = buildAgentBudgetEnvSnippet({ key: "kgb_abc", maxPerCallKas: "0.5", dailyLimitKas: "5" });
  assert.equal(s, "export KASGATE_AGENT_BUDGET_KEY=kgb_abc\nexport KASGATE_MAX_PER_CALL_KAS=0.5\nexport KASGATE_DAILY_LIMIT_KAS=5");
  assert.ok(buildAgentBudgetEnvSnippet({}).includes("KASGATE_AGENT_BUDGET_KEY=kgb_your_key_here"));
});

test("agent budgets docs, sitemap and llms.txt are wired, with clean prose", () => {
  assert.ok(PUBLIC_ROUTES.includes("/docs/agent-budgets"), "sitemap includes /docs/agent-budgets");
  assert.ok(llmsTxt(false).includes("/docs/agent-budgets"));
  assert.ok(llmsTxt(true).includes("/docs/agent-budgets"));
  const docs = readFileSync(join(root, "app/docs/page.tsx"), "utf8");
  assert.ok(docs.includes('href: "/docs/agent-budgets"'));
  for (const rel of [
    "components/agent-budgets-panel.tsx",
    "components/mcp-one-line-setup.tsx",
    "components/trust-guarantees.tsx",
    "app/docs/agent-budgets/page.tsx",
  ]) {
    const src = readFileSync(join(root, rel), "utf8");
    assert.doesNotMatch(src, /[\u2014\u2013]/, rel + " must not contain em or en dashes");
    assert.doesNotMatch(src, new RegExp("\\b" + "A" + "I" + "\\b"), rel + " must not mention autonomous intelligence labels");
    assert.doesNotMatch(src, /\bv2\b/i, rel + " must not use version labels");
  }
  const home = readFileSync(join(root, "app/developers/page.tsx"), "utf8");
  assert.ok(home.includes("McpOneLineSetup") && home.includes("TrustGuarantees"));
  const dir = readFileSync(join(root, "app/directory/page.tsx"), "utf8");
  assert.ok(dir.includes("TrustGuarantees"));
});
