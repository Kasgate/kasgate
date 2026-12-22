import { test } from "node:test";
import assert from "node:assert/strict";
import {
  startServer, postStart, startPayload, envelope, postKasgate, linkData, fakeShopify, fakeKasgate, testConfig, SHOP,
} from "./helpers.mjs";

async function begin(opts = {}) {
  const srv = await startServer(opts);
  const res = await postStart(srv.base, startPayload(opts.payload || {}));
  assert.equal(res.status, 200, JSON.stringify(res.json));
  const slug = srv.kasgate.calls[0].slug;
  return { srv, slug, redirect: res.json.redirect_url };
}

test("start: creates a single-use link and returns the hosted checkout redirect", async () => {
  const { srv, slug, redirect } = await begin();
  try {
    assert.match(slug, /^shopify-[a-z0-9]{1,24}-[0-9a-f]{12}$/);
    assert.equal(redirect, `https://testnet.kasgate.app/pay/${slug}`);
    const call = srv.kasgate.calls[0];
    assert.equal(call.amountUsd, "123.45");
    const rec = await srv.store.getBySlug(slug);
    assert.equal(rec.payment_session_id, "u0nwmSrNntjIWozmNslK5Tlq");
    assert.equal(rec.shop, SHOP);
    assert.equal(rec.expected_amount_cents, "12345");
    assert.equal(rec.currency, "USD");
    assert.equal(rec.network, "kaspa:testnet-10");
    assert.equal(JSON.stringify(rec).includes("buyer@example.com"), false, "no customer PII stored");
  } finally {
    await srv.close();
  }
});

test("start: retried identical request is idempotent (same link, no second link created)", async () => {
  const { srv, redirect } = await begin();
  try {
    const again = await postStart(srv.base, startPayload());
    assert.equal(again.status, 200);
    assert.equal(again.json.redirect_url, redirect);
    assert.equal(srv.kasgate.calls.length, 1);
    const conflict = await postStart(srv.base, startPayload({ amount: "99.00" }));
    assert.equal(conflict.status, 409);
  } finally {
    await srv.close();
  }
});

test("start: responses are no-store; health check works", async () => {
  const srv = await startServer();
  try {
    const res = await postStart(srv.base, startPayload());
    assert.equal(res.headers.get("cache-control"), "no-store");
    const h = await fetch(`${srv.base}/healthz`);
    assert.equal(h.status, 200);
    assert.equal((await fetch(`${srv.base}/nope`)).status, 404);
    assert.equal((await fetch(`${srv.base}/webhooks/kasgate`)).status, 405);
  } finally {
    await srv.close();
  }
});

test("start: invalid shop domains, SSRF-style and mismatched URLs are rejected", async () => {
  const srv = await startServer();
  try {
    for (const shop of ["evil.com", "shop.myshopify.com.evil.com", "-bad.myshopify.com", "SHOP.myshopify.com.local", "127.0.0.1", "", "a.myshopify.com:443"]) {
      const r = await postStart(srv.base, startPayload(), shop);
      assert.ok([400, 403].includes(r.status), `${shop} -> ${r.status}`);
    }
    assert.equal((await postStart(srv.base, startPayload(), "other-shop.myshopify.com")).status, 403);
    const bad = (data, extra = {}) => startPayload({ payment_method: { type: "offsite", data }, ...extra });
    const cases = [
      bad({ cancel_url: "http://kasgate-test-shop.myshopify.com/c" }),
      bad({ cancel_url: "https://other-shop.myshopify.com/c" }),
      bad({ cancel_url: "https://user:pw@kasgate-test-shop.myshopify.com/c" }),
      bad({ cancel_url: "https://127.0.0.1/c" }),
      bad({ cancel_url: "https://localhost/c" }),
      bad({ cancel_url: "https://169.254.169.254/latest" }),
      bad({ cancel_url: "https://[::1]/c" }),
      bad({ cancel_url: "javascript:alert(1)" }),
      bad({ cancel_url: "https://internal.service.internal/c" }),
      bad({}),
      bad({ cancel_url: `https://${SHOP}/c`, return_url: "http://example.com" }),
      startPayload({ return_url: "https://another.myshopify.com/" }),
    ];
    for (const c of cases) {
      const r = await postStart(srv.base, c);
      assert.equal(r.status, 400, JSON.stringify(c));
    }
    // Custom storefront domains are legitimate cancel URLs.
    assert.equal((await postStart(srv.base, bad({ cancel_url: "https://shop.example.com/checkouts/x" }))).status, 200);
    assert.equal(srv.kasgate.calls.length, 1);
  } finally {
    await srv.close();
  }
});

test("start: invalid payload fields rejected (gid, amount, currency, kind, json, size)", async () => {
  const srv = await startServer();
  try {
    assert.equal((await postStart(srv.base, startPayload({ gid: "gid://shopify/PaymentSession/other" }))).status, 400);
    assert.equal((await postStart(srv.base, startPayload({ gid: "gid://shopify/Order/u0nwmSrNntjIWozmNslK5Tlq" }))).status, 400);
    assert.equal((await postStart(srv.base, startPayload({ id: "../../x", gid: "gid://shopify/PaymentSession/../../x" }))).status, 400);
    for (const amount of ["0", "-1", "1.234", "abc", "", "1e3", true, null]) {
      assert.equal((await postStart(srv.base, startPayload({ amount }))).status, 422, String(amount));
    }
    assert.equal((await postStart(srv.base, startPayload({ currency: "EUR" }))).status, 422);
    assert.equal((await postStart(srv.base, startPayload({ kind: "authorization" }))).status, 422);
    assert.equal((await postStart(srv.base, startPayload({ payment_method: { type: "credit_card", data: {} } }))).status, 400);
    assert.equal((await postStart(srv.base, "{not json")).status, 400);
    assert.equal((await postStart(srv.base, JSON.stringify({ pad: "x".repeat(70000) }))).status, 413);
    assert.equal(srv.kasgate.calls.length, 0);
  } finally {
    await srv.close();
  }
});

test("start: gateway failure returns 502 and stores nothing", async () => {
  const kasgate = fakeKasgate();
  kasgate.fail = true;
  const srv = await startServer({ kasgate });
  try {
    assert.equal((await postStart(srv.base, startPayload())).status, 502);
    assert.equal(await srv.store.getSession("u0nwmSrNntjIWozmNslK5Tlq"), null);
  } finally {
    await srv.close();
  }
});

test("lifecycle: payment.detected -> pending, payment.confirmed -> resolve", async () => {
  const { srv, slug } = await begin();
  try {
    const d = await postKasgate(srv.base, envelope("payment.detected", linkData(slug, { status: "detected" })));
    assert.equal(d.status, 200);
    assert.equal(d.json.status, "pending");
    assert.equal(srv.shopify.calls[0].name, "pending");
    assert.equal(srv.shopify.calls[0].args[0], SHOP);
    assert.equal(srv.shopify.calls[0].args[1], "gid://shopify/PaymentSession/u0nwmSrNntjIWozmNslK5Tlq");
    assert.equal(srv.shopify.calls[0].args[2].reason, "PARTNER_ACTION_REQUIRED");
    assert.ok(Date.parse(srv.shopify.calls[0].args[2].pendingExpiresAt) > Date.now());

    const c = await postKasgate(srv.base, envelope("payment.confirmed", linkData(slug)));
    assert.equal(c.json.status, "resolved");
    assert.equal(srv.shopify.calls[1].name, "resolve");
    assert.equal((await srv.store.getBySlug(slug)).status, "resolved");

    // Later settlement.completed after resolution is ignored.
    const s = await postKasgate(srv.base, envelope("settlement.completed", linkData(slug)));
    assert.equal(s.json.status, "ignored_closed");
    assert.equal(srv.shopify.calls.length, 2);
  } finally {
    await srv.close();
  }
});

test("lifecycle: settlement.completed resolves directly", async () => {
  const { srv, slug } = await begin();
  try {
    const s = await postKasgate(srv.base, envelope("settlement.completed", linkData(slug)));
    assert.equal(s.json.status, "resolved");
    assert.deepEqual(srv.shopify.calls.map((c) => c.name), ["resolve"]);
  } finally {
    await srv.close();
  }
});

test("lifecycle: pay.kas_confirmed resolves native KAS but NOT stablecoin checkouts", async () => {
  const { srv, slug } = await begin();
  try {
    const stable = await postKasgate(srv.base, envelope("pay.kas_confirmed", linkData(slug, { rail: "base:usdc", stablecoin_settlement: { status: "waiting" } })));
    assert.equal(stable.json.status, "pending");
    const railOnly = await postKasgate(srv.base, envelope("pay.kas_confirmed", linkData(slug, { rail: "solana:usdt" })));
    assert.equal(railOnly.json.status, "already_pending");
    const blockOnly = await postKasgate(srv.base, envelope("pay.kas_confirmed", linkData(slug, { rail: "kas:kaspa", stablecoin_settlement: { status: "waiting" } })));
    assert.equal(blockOnly.json.status, "already_pending");
    assert.deepEqual(srv.shopify.calls.map((c) => c.name), ["pending"]);
    const settled = await postKasgate(srv.base, envelope("pay.stablecoin_settled", linkData(slug, { rail: "base:usdc" })));
    assert.equal(settled.json.status, "resolved");
  } finally {
    await srv.close();
  }
  const second = await begin();
  try {
    const native = await postKasgate(second.srv.base, envelope("pay.kas_confirmed", linkData(second.slug)));
    assert.equal(native.json.status, "resolved");
  } finally {
    await second.srv.close();
  }
});

test("lifecycle: amount mismatch holds the session and never resolves", async () => {
  for (const amount of ["123.44", "123.46", "1.00", undefined, "abc", 123.45e0 + 0.001]) {
    const { srv, slug } = await begin();
    try {
      const r = await postKasgate(srv.base, envelope("payment.confirmed", linkData(slug, { amount_usd: amount })));
      assert.equal(r.json.status, "held_amount_mismatch", String(amount));
      assert.equal(srv.shopify.calls.length, 0);
      const later = await postKasgate(srv.base, envelope("settlement.completed", linkData(slug)));
      assert.equal(later.json.status, "ignored_held");
      assert.equal(srv.shopify.calls.length, 0);
    } finally {
      await srv.close();
    }
  }
});

test("lifecycle: equivalent decimal forms of the same amount match exactly", async () => {
  for (const amount of ["123.45", "123.450"]) {
    const { srv, slug } = await begin();
    try {
      assert.equal((await postKasgate(srv.base, envelope("payment.confirmed", linkData(slug, { amount_usd: amount })))).json.status, "resolved");
    } finally {
      await srv.close();
    }
  }
});

test("lifecycle: duplicate event id is idempotent", async () => {
  const { srv, slug } = await begin();
  try {
    const ev = envelope("payment.confirmed", linkData(slug));
    assert.equal((await postKasgate(srv.base, ev)).json.status, "resolved");
    const dup = await postKasgate(srv.base, ev);
    assert.equal(dup.status, 200);
    assert.equal(dup.json.status, "duplicate");
    const det = envelope("payment.detected", linkData(slug));
    await postKasgate(srv.base, det);
    assert.equal((await postKasgate(srv.base, det)).json.status, "duplicate");
    assert.equal(srv.shopify.calls.length, 1);
  } finally {
    await srv.close();
  }
});

test("lifecycle: payment.expired is recorded by default (quote can be refreshed) and rejects when configured", async () => {
  const { srv, slug } = await begin();
  try {
    const r = await postKasgate(srv.base, envelope("payment.expired", linkData(slug, { status: "pending", display_state: "quote_expired" })));
    assert.equal(r.json.status, "expired_noted");
    assert.equal(srv.shopify.calls.length, 0);
    // Buyer refreshes the quote and pays: still resolves.
    assert.equal((await postKasgate(srv.base, envelope("payment.confirmed", linkData(slug)))).json.status, "resolved");
  } finally {
    await srv.close();
  }
  const strict = await begin({ config: testConfig({ rejectOnQuoteExpired: true }) });
  try {
    const r = await postKasgate(strict.srv.base, envelope("payment.expired", linkData(strict.slug, { status: "pending" })));
    assert.equal(r.json.status, "rejected");
    assert.equal(strict.srv.shopify.calls[0].name, "reject");
    assert.match(strict.srv.shopify.calls[0].args[2].merchantMessage, /EXPIRED/);
    const late = await postKasgate(strict.srv.base, envelope("payment.confirmed", linkData(strict.slug)));
    assert.equal(late.json.status, "ignored_closed");
  } finally {
    await strict.srv.close();
  }
});

test("lifecycle: unknown slug / non-link orders are acknowledged and ignored", async () => {
  const srv = await startServer();
  try {
    assert.equal((await postKasgate(srv.base, envelope("payment.confirmed", linkData("shopify-none-0123456789ab")))).json.status, "ignored_unknown_slug");
    assert.equal((await postKasgate(srv.base, envelope("payment.confirmed", linkData("x", { order_id: "order-123" })))).json.status, "ignored_not_shopify");
    assert.equal((await postKasgate(srv.base, envelope("webhook.test", {}))).json.status, "test_ok");
    assert.equal(srv.shopify.calls.length, 0);
  } finally {
    await srv.close();
  }
});

test("lifecycle: transient Shopify failure returns 502 so KasGate retries; retry then succeeds", async () => {
  let fail = true;
  const shopify = fakeShopify((name) => (fail && name === "resolve" ? { ok: false, retryable: true, error: "shopify_http_503" } : { ok: true }));
  const { srv, slug } = await begin({ shopify });
  try {
    const ev = envelope("payment.confirmed", linkData(slug));
    assert.equal((await postKasgate(srv.base, ev)).status, 502);
    assert.equal((await srv.store.getBySlug(slug)).status, "started");
    fail = false;
    assert.equal((await postKasgate(srv.base, ev)).json.status, "resolved");
  } finally {
    await srv.close();
  }
});

test("lifecycle: confirmation with failed/refunded status does not resolve", async () => {
  const { srv, slug } = await begin();
  try {
    assert.equal((await postKasgate(srv.base, envelope("payment.confirmed", linkData(slug, { status: "refunded" })))).json.status, "ignored_status");
    assert.equal(srv.shopify.calls.length, 0);
  } finally {
    await srv.close();
  }
});
