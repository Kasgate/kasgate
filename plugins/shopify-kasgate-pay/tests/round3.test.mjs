import { test } from "node:test";
import assert from "node:assert/strict";
import { startServer, postStart, startPayload, testConfig, SHOP } from "./helpers.mjs";
import { eventResolvesPayment } from "../src/kasgate-events.mjs";

const HOUR = 3600 * 1000;

test("R3 M1: resolved/rejected/held/resolve_failed sessions older than 25h still return 409 payment_session_closed", async () => {
  for (const status of ["resolved", "rejected", "held", "resolve_failed"]) {
    const clock = { now: Date.now() };
    const srv = await startServer({ clock });
    try {
      assert.equal((await postStart(srv.base, startPayload())).status, 200);
      const slug = srv.kasgate.calls[0].slug;
      const rec = await srv.store.getBySlug(slug);
      await srv.store.putSession({ ...rec, status });
      clock.now += 26 * HOUR;
      // Same id, same amount.
      const same = await postStart(srv.base, startPayload());
      assert.equal(same.status, 409, status);
      assert.equal(same.json.error, "payment_session_closed", status);
      // Same id, different amount must also be closed, not conflict/reopen.
      const diff = await postStart(srv.base, startPayload({ amount: "5.00" }));
      assert.equal(diff.status, 409, status);
      assert.equal(diff.json.error, "payment_session_closed", status);
      const after = await srv.store.getSession(rec.payment_session_id);
      assert.ok(after, status + " record kept");
      assert.equal(after.status, status);
      assert.equal(after.slug, slug);
      assert.equal(srv.kasgate.calls.length, 1, "no new link minted");
    } finally {
      await srv.close();
    }
  }
});

test("R3 M1: stale unpaid 'started' records are still replaced on retry", async () => {
  const clock = { now: Date.now() };
  const srv = await startServer({ clock });
  try {
    assert.equal((await postStart(srv.base, startPayload())).status, 200);
    clock.now += 26 * HOUR;
    assert.equal((await postStart(srv.base, startPayload({ amount: "9.00" }))).status, 200);
    assert.equal(srv.kasgate.calls.length, 2);
  } finally {
    await srv.close();
  }
});

test("R3 L1: bad-secret flood cannot exhaust the authenticated start budget", async () => {
  const srv = await startServer({ config: testConfig({ startRateLimitPerIp: 3, startRateLimitGlobal: 5 }) });
  try {
    const bad = { "X-KasGate-Start-Secret": "forged_secret_forged" };
    const statuses = [];
    for (let i = 0; i < 20; i += 1) statuses.push((await postStart(srv.base, startPayload(), SHOP, bad)).status);
    assert.ok(statuses.includes(401));
    assert.ok(statuses.includes(429), "failure bucket itself is bounded");
    for (let i = 0; i < 3; i += 1) assert.equal((await postStart(srv.base, startPayload())).status, 200);
    assert.equal((await postStart(srv.base, startPayload())).status, 429);
    const missing = await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": undefined });
    assert.equal(missing.status, 429); // failure bucket exhausted, legitimate budget untouched by it
  } finally {
    await srv.close();
  }
});

test("R3 L2: missing settlement_asset on a record falls back to config.settlementAsset", async () => {
  assert.equal(eventResolvesPayment("pay.kas_confirmed", {}, undefined), false);
  for (const [asset, resolves] of [["USDC", false], ["USDT", false], ["KAS", true]]) {
    const srv = await startServer({ config: testConfig({ settlementAsset: asset }) });
    try {
      assert.equal((await postStart(srv.base, startPayload())).status, 200);
      const slug = srv.kasgate.calls[0].slug;
      const rec = await srv.store.getBySlug(slug);
      delete rec.settlement_asset; // legacy record written before settlement_asset existed
      await srv.store.putSession(rec);
      const { envelope, postKasgate, linkData } = await import("./helpers.mjs");
      const data = linkData(slug);
      delete data.rail;
      const r = await postKasgate(srv.base, envelope("pay.kas_confirmed", data));
      assert.equal(r.json.status, resolves ? "resolved" : "pending", asset);
    } finally {
      await srv.close();
    }
  }
});
