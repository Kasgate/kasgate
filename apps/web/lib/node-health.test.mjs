import assert from "node:assert/strict";
import { test } from "node:test";
import { nodeHealthDetails, parseRole, readNodeHealth } from "./node-health.ts";

const at = "2026-12-03T10:05:00Z";

test("states follow the contract", () => {
  assert.equal(readNodeHealth({ is_synced: true, latency_ms: 42, uptime_24h: 1, last_checked_at: at }).state, "synced");
  assert.equal(readNodeHealth({ is_synced: false, latency_ms: 80, uptime_24h: 0.5, last_checked_at: at }).state, "syncing");
  assert.equal(readNodeHealth({ is_synced: null, latency_ms: null, uptime_24h: 0.9, last_checked_at: at }).state, "down");
});

test("never checked, absent or malformed shows no badge", () => {
  assert.equal(readNodeHealth({ is_synced: null, latency_ms: null, uptime_24h: null, last_checked_at: null }), null);
  assert.equal(readNodeHealth(undefined), null);
  assert.equal(readNodeHealth(null), null);
  assert.equal(readNodeHealth({ is_synced: "yes", last_checked_at: at }), null);
  assert.equal(readNodeHealth({ is_synced: null, last_checked_at: "not a date" }), null);
});

test("tooltip uses only sent, valid numbers", () => {
  assert.deepEqual(nodeHealthDetails(readNodeHealth({ is_synced: true, latency_ms: 1234, uptime_24h: 0.9876, last_checked_at: at })), [
    "Latency 1,234 ms (last check)",
    "Uptime 98.8% over 24 hours",
    "Last checked 2026-12-03 10:05 UTC",
  ]);
  assert.deepEqual(nodeHealthDetails(readNodeHealth({ is_synced: null, latency_ms: null, uptime_24h: 1.5, last_checked_at: at })), [
    "The last health check failed",
    "Last checked 2026-12-03 10:05 UTC",
  ]);
  assert.deepEqual(nodeHealthDetails(readNodeHealth({ is_synced: true })), []);
});

test("parseRole accepts known roles only", () => {
  assert.equal(parseRole("kaspa-node"), "kaspa-node");
  assert.equal(parseRole(["data", "x"]), "data");
  for (const bad of ["", "Kaspa-Node", "admin", null, undefined]) assert.equal(parseRole(bad), null);
});
