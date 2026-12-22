import { test } from "node:test";
import assert from "node:assert/strict";
import {
  startServer, postStart, startPayload, envelope, postKasgate, linkData, fakeShopify, testConfig, postCompliance, SHOP, START_SECRET,
} from "./helpers.mjs";
import { loadConfig } from "../src/config.mjs";
import { MemoryStore } from "../src/store.mjs";
import { isPublicIpv6, isPublicHost } from "../src/net-guard.mjs";
import { eventResolvesPayment } from "../src/kasgate-events.mjs";

const HOUR = 3600 * 1000;

async function begin(opts = {}) {
  const srv = await startServer(opts);
  const res = await postStart(srv.base, startPayload());
  assert.equal(res.status, 200, JSON.stringify(res.json));
  return { srv, slug: srv.kasgate.calls[0].slug };
}

// ---------------- M1 / M2: start endpoint hardening ----------------

test("M1: start fails closed with 503 when no shop token/allowlist is configured", async () => {
  const config = testConfig({ shopifyTokens: new Map() });
  const srv = await startServer({ config });
  try {
    const r = await postStart(srv.base, startPayload(), "arbitrary-shop.myshopify.com");
    assert.equal(r.status, 503);
    assert.equal(r.json.error, "no_shops_configured");
    assert.equal(srv.kasgate.calls.length, 0);
  } finally {
    await srv.close();
  }
});

test("M1: SHOPIFY_START_SECRET is required unless explicitly opted out outside production", () => {
  const base = { KASGATE_NETWORK: "testnet", SHOPIFY_SHOP_DOMAIN: SHOP, SHOPIFY_ACCESS_TOKEN: "t" };
  assert.ok(loadConfig({ ...base }).missing.includes("SHOPIFY_START_SECRET"));
  assert.ok(loadConfig({ ...base, NODE_ENV: "production", SHOPIFY_ALLOW_UNAUTHENTICATED_START: "true" }).missing.includes("SHOPIFY_START_SECRET"));
  assert.equal(loadConfig({ ...base, NODE_ENV: "production", SHOPIFY_ALLOW_UNAUTHENTICATED_START: "true" }).allowUnauthenticatedStart, false);
  assert.equal(loadConfig({ ...base, SHOPIFY_ALLOW_UNAUTHENTICATED_START: "true" }).allowUnauthenticatedStart, true);
  assert.ok(!loadConfig({ ...base, SHOPIFY_START_SECRET: START_SECRET }).missing.includes("SHOPIFY_START_SECRET"));
  assert.throws(() => loadConfig({ ...base, SHOPIFY_START_SECRET: "short" }));
});

test("M1: start returns 503 when no start secret is configured, 401 on missing/wrong secret, 200 with correct secret", async () => {
  const noSecret = await startServer({ config: testConfig({ startSecret: "", allowUnauthenticatedStart: false }) });
  try {
    assert.equal((await postStart(noSecret.base, startPayload())).status, 503);
  } finally {
    await noSecret.close();
  }
  const srv = await startServer();
  try {
    assert.equal((await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": undefined })).status, 401);
    assert.equal((await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": "wrong_secret_wrong_secret" })).status, 401);
    assert.equal((await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": START_SECRET + "x" })).status, 401);
    assert.equal((await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": START_SECRET })).status, 200);
    const bearer = await postStart(srv.base, startPayload({ id: "second", gid: "gid://shopify/PaymentSession/second" }), SHOP, {
      "X-KasGate-Start-Secret": undefined,
      Authorization: "Bearer " + START_SECRET,
    });
    assert.equal(bearer.status, 200);
    assert.equal(srv.kasgate.calls.length, 2);
  } finally {
    await srv.close();
  }
});

test("M1: unauthenticated start only when opted out (non-production)", async () => {
  const srv = await startServer({ config: testConfig({ startSecret: "", allowUnauthenticatedStart: true }) });
  try {
    assert.equal((await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": undefined })).status, 200);
  } finally {
    await srv.close();
  }
});

test("M1: per-IP sliding-window rate limit returns 429 with Retry-After", async () => {
  const clock = { now: Date.now() };
  const srv = await startServer({ config: testConfig({ startRateLimitPerIp: 3, startRateLimitGlobal: 100 }), clock });
  try {
    for (let i = 0; i < 3; i += 1) assert.equal((await postStart(srv.base, startPayload())).status, 200);
    const limited = await postStart(srv.base, startPayload());
    assert.equal(limited.status, 429);
    assert.ok(Number(limited.headers.get("retry-after")) >= 1);
    // Bad-secret requests use their own failure bucket and do not consume this budget.
    assert.equal((await postStart(srv.base, startPayload(), SHOP, { "X-KasGate-Start-Secret": "nope" })).status, 401);
    clock.now += 61_000;
    assert.equal((await postStart(srv.base, startPayload())).status, 200);
  } finally {
    await srv.close();
  }
});

test("M1: global rate limit caps total start requests", async () => {
  const srv = await startServer({ config: testConfig({ startRateLimitPerIp: 100, startRateLimitGlobal: 2 }) });
  try {
    assert.equal((await postStart(srv.base, startPayload())).status, 200);
    assert.equal((await postStart(srv.base, startPayload())).status, 200);
    assert.equal((await postStart(srv.base, startPayload())).status, 429);
  } finally {
    await srv.close();
  }
});

test("M2: stale started sessions are pruned after the TTL so ids cannot be squatted and storage stays bounded", async () => {
  const clock = { now: Date.now() };
  const store = new MemoryStore({ ttlMs: 24 * HOUR, maxSessions: 100 });
  const { srv, slug } = await begin({ clock, store });
  try {
    clock.now += 25 * HOUR;
    assert.equal(await store.prune(clock.now), 1);
    assert.equal(await store.getBySlug(slug), null);
    // Same payment session id can start again with a fresh link after the stale record expired.
    const again = await postStart(srv.base, startPayload());
    assert.equal(again.status, 200);
    assert.equal(srv.kasgate.calls.length, 2);
    assert.notEqual(srv.kasgate.calls[1].slug, slug);
  } finally {
    await srv.close();
  }
});

test("M2: lazy pruning on start removes a stale record for the same id", async () => {
  const clock = { now: Date.now() };
  const { srv, slug } = await begin({ clock });
  try {
    clock.now += 25 * HOUR;
    const again = await postStart(srv.base, startPayload({ amount: "50.00" }));
    assert.equal(again.status, 200); // not a 409 conflict with the stale record
    assert.equal(await srv.store.getBySlug(slug), null);
  } finally {
    await srv.close();
  }
});

test("M2: pending sessions are kept for 72h; store cap evicts closed records and refuses when full of open ones", async () => {
  const store = new MemoryStore({ ttlMs: 24 * HOUR, maxSessions: 2 });
  const t0 = Date.now();
  const mk = (id, status, at) => ({ payment_session_id: id, slug: "shopify-" + id + "-0123456789ab", shop: SHOP, status, created_at: new Date(at).toISOString(), updated_at: new Date(at).toISOString() });
  await store.putSession(mk("a", "pending", t0));
  await store.prune(t0 + 48 * HOUR);
  assert.ok(await store.getSession("a"));
  await store.prune(t0 + 73 * HOUR);
  assert.equal(await store.getSession("a"), null);

  await store.putSession(mk("b", "started", t0));
  await store.putSession(mk("c", "resolved", t0));
  assert.equal(await store.reserveSlot(t0 + HOUR), true);
  assert.equal(await store.getSession("c"), null);
  assert.ok(await store.getSession("b"));
  await store.putSession(mk("d", "started", t0));
  assert.equal(await store.reserveSlot(t0 + HOUR), false);

  const srv = await startServer({ store });
  try {
    const r = await postStart(srv.base, startPayload());
    assert.equal(r.status, 503);
    assert.equal(r.json.error, "session_store_full");
    assert.equal(srv.kasgate.calls.length, 0);
  } finally {
    await srv.close();
  }
});

// ---------------- L1 ----------------

test("L1: pay.kas_confirmed without rail resolves only sessions created for KAS settlement", async () => {
  assert.equal(eventResolvesPayment("pay.kas_confirmed", {}, "KAS"), true);
  assert.equal(eventResolvesPayment("pay.kas_confirmed", {}, "USDC"), false);
  assert.equal(eventResolvesPayment("pay.kas_confirmed", { rail: "" }, "USDT"), false);
  assert.equal(eventResolvesPayment("pay.kas_confirmed", { rail: "kas:kaspa" }, "USDC"), true);

  for (const asset of ["USDC", "USDT"]) {
    const { srv, slug } = await begin({ config: testConfig({ settlementAsset: asset }) });
    try {
      assert.equal((await srv.store.getBySlug(slug)).settlement_asset, asset);
      const data = linkData(slug);
      delete data.rail;
      const r = await postKasgate(srv.base, envelope("pay.kas_confirmed", data));
      assert.equal(r.json.status, "pending");
      assert.deepEqual(srv.shopify.calls.map((c) => c.name), ["pending"]);
    } finally {
      await srv.close();
    }
  }
  const kas = await begin();
  try {
    const data = linkData(kas.slug);
    delete data.rail;
    assert.equal((await postKasgate(kas.srv.base, envelope("pay.kas_confirmed", data))).json.status, "resolved");
  } finally {
    await kas.srv.close();
  }
});

// ---------------- L2 ----------------

test("L2: non-retryable resolve refusal marks resolve_failed and returns 502 (event not silently done)", async () => {
  let refuse = true;
  const shopify = fakeShopify((name) => (refuse && name === "resolve" ? { ok: false, retryable: false, error: "shopify_user_errors" } : { ok: true }));
  const { srv, slug } = await begin({ shopify });
  try {
    const ev = envelope("payment.confirmed", linkData(slug));
    const r = await postKasgate(srv.base, ev);
    assert.equal(r.status, 502);
    assert.equal(r.json.status, "resolve_failed");
    assert.equal((await srv.store.getBySlug(slug)).status, "resolve_failed");
    assert.equal(await srv.store.hasEvent(ev.id), false);
    // A detected event meanwhile does not move it back to pending.
    assert.equal((await postKasgate(srv.base, envelope("payment.detected", linkData(slug)))).json.status, "already_pending");
    refuse = false;
    const retry = await postKasgate(srv.base, ev);
    assert.equal(retry.status, 200);
    assert.equal(retry.json.status, "resolved");
  } finally {
    await srv.close();
  }
});

// ---------------- L3 ----------------

test("L3: shop/redact during an in-flight webhook does not resurrect the redacted session", async () => {
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  let entered;
  const enteredP = new Promise((resolve) => {
    entered = resolve;
  });
  const shopify = fakeShopify();
  shopify.paymentSessionResolve = async (...args) => {
    shopify.calls.push({ name: "resolve", args });
    entered();
    await gate;
    return { ok: true };
  };
  const { srv, slug } = await begin({ shopify });
  try {
    const webhook = postKasgate(srv.base, envelope("payment.confirmed", linkData(slug)));
    await enteredP; // webhook holds the session lock and is waiting on Shopify
    const redact = postCompliance(srv.base, "shop/redact", { shop_id: 1, shop_domain: SHOP });
    await new Promise((r) => setTimeout(r, 50));
    release();
    await webhook;
    assert.equal((await redact).status, 200);
    assert.equal(await srv.store.getBySlug(slug), null);
    assert.equal((await srv.store.listByShop(SHOP)).length, 0);
  } finally {
    await srv.close();
  }
});

test("L3: updateSession never recreates a deleted record; insertSession honours redaction tombstones", async () => {
  const store = new MemoryStore();
  const rec = { payment_session_id: "x", slug: "shopify-x-0123456789ab", shop: SHOP, status: "started" };
  assert.equal(await store.insertSession(rec, 1000), true);
  await store.deleteShop(SHOP, 2000);
  assert.equal(await store.updateSession({ ...rec, status: "resolved" }), false);
  assert.equal(await store.getSession("x"), null);
  assert.equal(await store.insertSession(rec, 1500), false); // start began before redaction
  assert.equal(await store.insertSession(rec, 2500), true); // new start after redaction
});

// ---------------- L4 ----------------

test("L4: compliance topic/payload mismatch (topic swap) is rejected", async () => {
  const srv = await startServer();
  try {
    await postStart(srv.base, startPayload());
    const slug = srv.kasgate.calls[0].slug;
    const customerBody = { shop_id: 1, shop_domain: SHOP, customer: { id: 2, email: "a@example.com" }, orders_requested: [1] };
    const swapped = await postCompliance(srv.base, "shop/redact", customerBody);
    assert.equal(swapped.status, 400);
    assert.equal(swapped.json.error, "topic_payload_mismatch");
    assert.ok(await srv.store.getBySlug(slug), "shop data not deleted by swapped topic");
    assert.equal((await postCompliance(srv.base, "shop/redact", { shop_id: 1, shop_domain: SHOP, orders_to_redact: [1] })).status, 400);
    assert.equal((await postCompliance(srv.base, "customers/redact", { shop_id: 1, shop_domain: SHOP })).status, 400);
    assert.equal((await postCompliance(srv.base, "customers/data_request", { shop_id: 1, shop_domain: SHOP, customer: { id: 1 }, orders_to_redact: [3] })).status, 400);
    assert.equal((await postCompliance(srv.base, "customers/redact", { shop_id: 1, shop_domain: SHOP, customer: { id: 1 }, orders_to_redact: [3] })).status, 200);
    assert.equal((await postCompliance(srv.base, "shop/redact", { shop_id: 1, shop_domain: SHOP })).status, 200);
  } finally {
    await srv.close();
  }
});

test("L4: compliance deliveries are deduplicated on X-Shopify-Webhook-Id", async () => {
  const srv = await startServer();
  try {
    const body = { shop_id: 1, shop_domain: SHOP, customer: { id: 2 }, orders_to_redact: [] };
    assert.equal((await postCompliance(srv.base, "customers/redact", body, { webhookId: "wh-1" })).json.status, "acknowledged");
    assert.equal((await postCompliance(srv.base, "customers/redact", body, { webhookId: "wh-1" })).json.status, "duplicate");
    assert.equal((await postCompliance(srv.base, "customers/redact", body, { webhookId: "wh-2" })).json.status, "acknowledged");
    assert.equal((await postCompliance(srv.base, "customers/redact", body, { webhookId: "bad id!" })).status, 400);
  } finally {
    await srv.close();
  }
});

// ---------------- N2 / N3 ----------------

test("N2: IPv6 SSRF guard blocks 6to4, site-local and local-use NAT64 ranges", () => {
  for (const ip of ["2002:7f00:1::", "2002:c0a8:1::1", "2002::1", "fec0::1", "feff:ffff::1", "64:ff9b:1::1", "64:ff9b:1:ffff::7f00:1"]) {
    assert.equal(isPublicIpv6(ip), false, ip);
    assert.equal(isPublicHost(ip), false, ip);
  }
  assert.equal(isPublicIpv6("2003::1"), true);
  assert.equal(isPublicIpv6("2606:4700::1111"), true);
});

test("N3: ALLOW_TEST_PAYMENTS_ON_MAINNET is read by loadConfig", async () => {
  assert.equal(loadConfig({ ALLOW_TEST_PAYMENTS_ON_MAINNET: "true" }).allowTestPaymentsOnMainnet, true);
  assert.equal(loadConfig({}).allowTestPaymentsOnMainnet, false);
  const blocked = await startServer({ config: testConfig({ network: "kaspa:mainnet" }) });
  try {
    assert.equal((await postStart(blocked.base, startPayload({ test: true }))).status, 422);
  } finally {
    await blocked.close();
  }
  const allowed = await startServer({ config: testConfig({ network: "kaspa:mainnet", allowTestPaymentsOnMainnet: true }) });
  try {
    assert.equal((await postStart(allowed.base, startPayload({ test: true }))).status, 200);
  } finally {
    await allowed.close();
  }
});
