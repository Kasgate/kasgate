import assert from "node:assert/strict";
import test from "node:test";
import { formatPlaygroundBody, isValidDirectorySlug, statusBadgeTone } from "./directory-playground.ts";

test("isValidDirectorySlug accepts valid slugs and rejects path traversal or invalid characters", () => {
  for (const good of ["a", "demo-httpbin", "kaspa-utxos", "price-feed-1", "a".repeat(80)]) {
    assert.equal(isValidDirectorySlug(good), true, "expected valid: " + good);
  }
  for (const bad of ["", "-leading", "UPPER", "../admin", "a/b", "a%2Fb", "a..b", "has space", "a".repeat(81), null, undefined, 42]) {
    assert.equal(isValidDirectorySlug(bad), false, "expected invalid: " + String(bad));
  }
});

test("formatPlaygroundBody pretty prints JSON objects and JSON strings, and preserves plain text", () => {
  const fromObj = formatPlaygroundBody({ ok: true, block: 123 }, "application/json");
  assert.equal(fromObj.isJson, true);
  assert.ok(fromObj.text.includes('\n  "ok": true'));

  const fromJsonStr = formatPlaygroundBody('{"hello":"kaspa"}', "application/json");
  assert.equal(fromJsonStr.isJson, true);
  assert.ok(fromJsonStr.text.includes('"hello": "kaspa"'));

  const fromText = formatPlaygroundBody("plain text payload", "text/plain");
  assert.equal(fromText.isJson, false);
  assert.equal(fromText.text, "plain text payload");

  const fromEmpty = formatPlaygroundBody("", "text/plain");
  assert.equal(fromEmpty.isJson, false);
  assert.equal(fromEmpty.text, "(empty response body)");
});

test("statusBadgeTone maps HTTP status ranges cleanly", () => {
  assert.equal(statusBadgeTone(200), "ok");
  assert.equal(statusBadgeTone(204), "ok");
  assert.equal(statusBadgeTone(404), "warn");
  assert.equal(statusBadgeTone(429), "warn");
  assert.equal(statusBadgeTone(500), "error");
  assert.equal(statusBadgeTone(503), "error");
});
