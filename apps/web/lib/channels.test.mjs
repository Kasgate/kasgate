import assert from "node:assert/strict";
import { test } from "node:test";
import { buildCloseCommand, channelStatusChip, closableFromLabel, closableLabel, closeByLabel } from "./channels.ts";

test("status chips cover every status", () => {
  assert.equal(channelStatusChip("open").label, "open");
  assert.equal(channelStatusChip("closed").label, "closed");
  assert.equal(channelStatusChip("refunded").label, "refunded");
});

test("closable label only applies to open channels", () => {
  assert.equal(closableLabel("open", true), "Closable now");
  assert.equal(closableLabel("open", false), "Not yet closable");
  assert.equal(closableLabel("closed", true), "Not applicable");
  assert.equal(closableLabel("refunded", false), "Not applicable");
});

test("closable from label formats the gateway threshold in KAS", () => {
  assert.equal(closableFromLabel("40000000"), "closable from 0.4 KAS");
  assert.equal(closableFromLabel(40000000n), "closable from 0.4 KAS");
});

test("close-by shows DAA with approximate time, unknown when null, dash when not open", () => {
  assert.equal(closeByLabel("open", 1234567, "2026-12-03T10:00:00Z"), "DAA 1,234,567 · ≈ 2026-12-03 10:00:00 UTC");
  assert.equal(closeByLabel("open", 99, null), "DAA 99 · unknown");
  assert.equal(closeByLabel("open", 99, "garbage"), "DAA 99 · unknown");
  assert.equal(closeByLabel("closed", 99, null), "—");
});

test("close command is built from the channel id and gateway, and rejects unsafe input", () => {
  assert.equal(
    buildCloseCommand("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "https://gw.example.io"),
    "KASGATE_MERCHANT_KEY_FILE=/path/to/merchant.key KASGATE_API_KEY=kg_... kasgate-channel close --channel-id aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa --network testnet-10 --gateway https://gw.example.io",
  );
  assert.equal(buildCloseCommand("a; rm -rf /", "https://gw.example.io"), null);
  assert.equal(buildCloseCommand("ch1", "https://gw.example.io; echo hi"), null);
  assert.equal(buildCloseCommand("", "http://localhost:8000"), null);
  assert.equal(buildCloseCommand("ch_abc-1", "https://gw.example.io"), null);
  assert.equal(buildCloseCommand("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "https://gw.example.io"), null);
  assert.equal(buildCloseCommand("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "https://gw.example.io"), null);
});
