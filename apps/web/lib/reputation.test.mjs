import assert from "node:assert/strict";
import { test } from "node:test";
import { meetsMinScore, parseMinScore, readReputation, reputationDetails } from "./reputation.ts";

const full = { score: 87, success_rate: 0.973, paid_calls_30d: 412, distinct_payers_30d: 31, tenure_days: 64, updated_at: "2026-12-03T09:00:00Z" };

test("absent or malformed reputation shows nothing", () => {
  assert.equal(readReputation(undefined), null);
  assert.equal(readReputation(null), null);
  assert.equal(readReputation({ ...full, score: 101 }), null);
  assert.equal(readReputation({ ...full, score: 50.5 }), null);
  assert.equal(readReputation({ ...full, score: "90" }), null);
});

test("null score is New and keeps real counts only", () => {
  const view = readReputation({ score: null, success_rate: null, paid_calls_30d: 7, distinct_payers_30d: 2, tenure_days: 3, updated_at: full.updated_at });
  assert.equal(view.score, null);
  assert.equal(view.successRate, undefined);
  const lines = reputationDetails(view);
  assert.match(lines[0], /^New seller/);
  assert.ok(lines.includes("7 paid calls in the last 30 days"));
  assert.ok(lines.includes("2 distinct payers"));
  assert.ok(lines.includes("Tenure 3 days"));
});

test("tooltip lines from a full record", () => {
  assert.deepEqual(reputationDetails(readReputation(full)), ["Success rate 97.3%", "412 paid calls in the last 30 days", "31 distinct payers", "Tenure 64 days"]);
});

test("missing fields are skipped, not invented", () => {
  assert.deepEqual(reputationDetails(readReputation({ score: 60 })), []);
});

test("parseMinScore accepts integers 0-100 only", () => {
  assert.equal(parseMinScore("0"), 0);
  assert.equal(parseMinScore("75"), 75);
  assert.equal(parseMinScore(["90", "10"]), 90);
  for (const bad of ["", "101", "-1", "7.5", "abc", "1000", null, undefined]) assert.equal(parseMinScore(bad), null);
});

test("meetsMinScore matches the catalog rule", () => {
  assert.equal(meetsMinScore(undefined, null), true);
  assert.equal(meetsMinScore(undefined, 0), false);
  assert.equal(meetsMinScore({ ...full, score: null }, 0), false);
  assert.equal(meetsMinScore(full, 87), true);
  assert.equal(meetsMinScore(full, 88), false);
});
