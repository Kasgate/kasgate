import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { startServer, postStart, startPayload, postCompliance, SHOP } from "./helpers.mjs";
import { MemoryStore, createStore } from "../src/store.mjs";

const HOUR = 3600 * 1000;

async function closedSession(srv, status) {
  assert.equal((await postStart(srv.base, startPayload())).status, 200);
  const slug = srv.kasgate.calls[0].slug;
  const rec = await srv.store.getBySlug(slug);
  await srv.store.putSession({ ...rec, status });
  return rec;
}

test("R4: prune() after 25h removes a resolved record but a start retry still gets 409 payment_session_closed", async () => {
  const clock = { now: Date.now() };
  const srv = await startServer({ clock });
  try {
    const rec = await closedSession(srv, "resolved");
    clock.now += 25 * HOUR;
    assert.equal(await srv.store.prune(clock.now), 1);
    assert.equal(await srv.store.getSession(rec.payment_session_id), null);
    assert.equal(await srv.store.isClosedSession(rec.payment_session_id), true);
    const retry = await postStart(srv.base, startPayload());
    assert.equal(retry.status, 409);
    assert.equal(retry.json.error, "payment_session_closed");
    assert.equal(srv.kasgate.calls.length, 1, "no new link minted");
  } finally {
    await srv.close();
  }
});

test("R4: reserveSlot() full-store eviction of a resolved session still blocks reopening", async () => {
  const store = new MemoryStore({ maxSessions: 2 });
  const clock = { now: Date.now() };
  const srv = await startServer({ store, clock });
  try {
    const rec = await closedSession(srv, "resolved");
    // Fill the store with recent open records.
    for (const id of ["other1"]) {
      await store.putSession({ payment_session_id: id, slug: "shopify-" + id + "-0123456789ab", shop: SHOP, status: "started", created_at: new Date(clock.now).toISOString(), updated_at: new Date(clock.now).toISOString() });
    }
    assert.equal(store.sessions.size, 2);
    const fresh = await postStart(srv.base, startPayload({ id: "brandnew", gid: "gid://shopify/PaymentSession/brandnew" }));
    assert.equal(fresh.status, 200);
    assert.equal(await store.getSession(rec.payment_session_id), null, "resolved record evicted");
    assert.equal(await store.isClosedSession(rec.payment_session_id), true);
    const retry = await postStart(srv.base, startPayload());
    assert.equal(retry.status, 409);
    assert.equal(retry.json.error, "payment_session_closed");
  } finally {
    await srv.close();
  }
});

test("R4: held records survive 25h; held/resolve_failed are evicted only after resolved/rejected", async () => {
  const clock = { now: Date.now() };
  const srv = await startServer({ clock });
  try {
    const rec = await closedSession(srv, "held");
    clock.now += 25 * HOUR;
    await srv.store.prune(clock.now);
    assert.equal((await srv.store.getSession(rec.payment_session_id))?.status, "held");
    assert.equal((await postStart(srv.base, startPayload())).json.error, "payment_session_closed");
    clock.now += 30 * 24 * HOUR;
    await srv.store.prune(clock.now);
    assert.equal(await srv.store.getSession(rec.payment_session_id), null);
    assert.equal((await postStart(srv.base, startPayload())).json.error, "payment_session_closed");
  } finally {
    await srv.close();
  }

  const store = new MemoryStore({ maxSessions: 3 });
  const t = Date.now();
  const mk = (id, status, ageH) => ({ payment_session_id: id, slug: "shopify-" + id + "-0123456789ab", shop: SHOP, status, updated_at: new Date(t - ageH * HOUR).toISOString() });
  await store.putSession(mk("heldold", "held", 10));
  await store.putSession(mk("failedold", "resolve_failed", 9));
  await store.putSession(mk("resolvednew", "resolved", 1));
  assert.equal(await store.reserveSlot(t), true);
  assert.equal(await store.getSession("resolvednew"), null);
  assert.ok(await store.getSession("heldold"));
  assert.ok(await store.getSession("failedold"));
  assert.equal(await store.isClosedSession("resolvednew"), true);
});

test("R4: shop/redact clears closed-session tombstones for that shop only; tombstones are bounded FIFO", async () => {
  const clock = { now: Date.now() };
  const srv = await startServer({ clock });
  try {
    const rec = await closedSession(srv, "rejected");
    clock.now += 25 * HOUR;
    await srv.store.prune(clock.now);
    assert.equal(await srv.store.isClosedSession(rec.payment_session_id), true);
    srv.store.closedSessions.set("foreign", { shop: "another-shop.myshopify.com", closedAt: clock.now });
    assert.equal((await postCompliance(srv.base, "shop/redact", { shop_id: 1, shop_domain: SHOP })).status, 200);
    assert.equal(await srv.store.isClosedSession(rec.payment_session_id), false);
    assert.equal(await srv.store.isClosedSession("foreign"), true);
  } finally {
    await srv.close();
  }

  const store = new MemoryStore();
  store.maxClosedTombstones = 3;
  for (const id of ["a", "b", "c", "d"]) store._rememberClosed({ payment_session_id: id, shop: SHOP, status: "resolved" });
  assert.deepEqual([...store.closedSessions.keys()], ["b", "c", "d"]);
  store._rememberClosed({ payment_session_id: "open", shop: SHOP, status: "started" });
  assert.equal(store.closedSessions.has("open"), false);
});

test("R4: FileStore persists closed-session tombstones across reloads", async () => {
  const dir = await mkdtemp(join(tmpdir(), "kg-shopify-r4-"));
  try {
    const path = join(dir, "store.json");
    const store = await createStore(path);
    const t = Date.now();
    await store.putSession({ payment_session_id: "r1", slug: "shopify-r1-0123456789ab", shop: SHOP, status: "resolved", updated_at: new Date(t - 48 * HOUR).toISOString() });
    await store.prune(t);
    const reloaded = await createStore(path);
    assert.equal(await reloaded.isClosedSession("r1"), true);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
