import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { startServer, postStart, startPayload, postCompliance, SHOP, envelope, postKasgate, linkData } from "./helpers.mjs";
import { FileStore, createStore } from "../src/store.mjs";
import { KasgateClient } from "../src/kasgate-client.mjs";
import { ShopifyClient } from "../src/shopify-client.mjs";
import { requestJson } from "../src/http-json.mjs";
import { loadConfig } from "../src/config.mjs";

const customer = { id: 191167, email: "john@example.com", phone: "555-625-1199" };

test("compliance: customers/data_request and customers/redact acknowledged", async () => {
  const srv = await startServer();
  try {
    const a = await postCompliance(srv.base, "customers/data_request", { shop_id: 954889, shop_domain: SHOP, orders_requested: [299938], customer, data_request: { id: 9999 } });
    assert.equal(a.status, 200);
    assert.equal(a.json.customer_data_stored, false);
    const b = await postCompliance(srv.base, "customers/redact", { shop_id: 954889, shop_domain: SHOP, customer, orders_to_redact: [299938] });
    assert.equal(b.status, 200);
    assert.equal((await postCompliance(srv.base, "orders/create", { shop_domain: SHOP })).status, 404);
    assert.equal((await postCompliance(srv.base, "shop/redact", { shop_id: 1, shop_domain: "evil.com" })).status, 400);
  } finally {
    await srv.close();
  }
});

test("compliance: shop/redact deletes the shop's correlations", async () => {
  const srv = await startServer();
  try {
    assert.equal((await postStart(srv.base, startPayload())).status, 200);
    const slug = srv.kasgate.calls[0].slug;
    assert.ok(await srv.store.getBySlug(slug));
    const r = await postCompliance(srv.base, "shop/redact", { shop_id: 954889, shop_domain: SHOP });
    assert.equal(r.status, 200);
    assert.equal(await srv.store.getBySlug(slug), null);
    const late = await postKasgate(srv.base, envelope("payment.confirmed", linkData(slug)));
    assert.equal(late.json.status, "ignored_unknown_slug");
    assert.equal(srv.shopify.calls.length, 0);
  } finally {
    await srv.close();
  }
});

test("compliance: 503 when Shopify secret unconfigured", async () => {
  const srv = await startServer();
  srv.config.shopifyApiSecret = "";
  try {
    assert.equal((await postCompliance(srv.base, "shop/redact", { shop_domain: SHOP })).status, 503);
  } finally {
    await srv.close();
  }
});

test("file store persists correlations across reloads", async () => {
  const dir = await mkdtemp(join(tmpdir(), "kg-shopify-"));
  try {
    const path = join(dir, "store.json");
    const store = await createStore(path);
    assert.ok(store instanceof FileStore);
    const srv = await startServer({ store });
    let slug;
    try {
      await postStart(srv.base, startPayload());
      slug = srv.kasgate.calls[0].slug;
      await postKasgate(srv.base, envelope("payment.detected", linkData(slug)));
    } finally {
      await srv.close();
    }
    const reloaded = await createStore(path);
    const rec = await reloaded.getBySlug(slug);
    assert.equal(rec.status, "pending");
    assert.equal(await reloaded.deleteShop(SHOP), 1);
    assert.equal(await (await createStore(path)).getBySlug(slug), null);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("config: rejects unsafe gateway/checkout URLs and invalid networks", () => {
  assert.throws(() => loadConfig({ KASGATE_GATEWAY_URL: "http://gw.kasgate.app" }));
  assert.throws(() => loadConfig({ KASGATE_GATEWAY_URL: "https://127.0.0.1" }));
  assert.throws(() => loadConfig({ KASGATE_CHECKOUT_URL: "https://user:pw@testnet.kasgate.app" }));
  assert.throws(() => loadConfig({ KASGATE_NETWORK: "devnet" }));
  const cfg = loadConfig({ KASGATE_NETWORK: "mainnet" });
  assert.equal(cfg.gatewayUrl, "https://gw.kasgate.app");
  assert.equal(cfg.checkoutUrl, "https://kasgate.app");
  assert.ok(cfg.missing.includes("KASGATE_WEBHOOK_SECRET"));
});

const publicResolver = async () => [{ address: "203.0.113.0", family: 4 }].map(() => ({ address: "8.8.8.8", family: 4 }));
const privateResolver = async () => [{ address: "10.0.0.5", family: 4 }];

test("http client: SSRF guards reject non-https, private hosts, credentials; DNS rebinding to private rejected", async () => {
  const neverFetch = async () => {
    throw new Error("fetch must not be called");
  };
  for (const baseUrl of ["http://gw.kasgate.app", "https://127.0.0.1", "https://10.0.0.1", "https://[::1]", "https://u:p@gw.kasgate.app", "https://localhost", "file:///etc/passwd"]) {
    await assert.rejects(requestJson({ baseUrl, path: "/x", fetchImpl: neverFetch, resolver: publicResolver }), /unsafe_upstream_url/, baseUrl);
  }
  await assert.rejects(requestJson({ baseUrl: "https://gw.kasgate.app", path: "/x", fetchImpl: neverFetch, resolver: privateResolver }), /unsafe_upstream_address/);
  await assert.rejects(
    requestJson({ baseUrl: "https://gw.kasgate.app", path: "/x", fetchImpl: neverFetch, resolver: async () => [{ address: "8.8.8.8" }, { address: "169.254.169.254" }] }),
    /unsafe_upstream_address/,
  );
});

test("http client: redirects are not followed and errors are sanitised", async () => {
  let seen;
  const redirecting = async (url, init) => {
    seen = init;
    throw new TypeError("fetch failed: redirect with secret kg_live_secret");
  };
  await assert.rejects(
    requestJson({ baseUrl: "https://gw.kasgate.app", path: "/x", fetchImpl: redirecting, resolver: publicResolver }),
    (err) => err.code === "upstream_unreachable" && !err.message.includes("kg_live_secret"),
  );
  assert.equal(seen.redirect, "error");
});

test("kasgate client: creates single-use link with bearer auth and validates the response", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url: String(url), init });
    const body = JSON.parse(init.body);
    return new Response(JSON.stringify({ id: "11111111-2222-3333-4444-555555555555", slug: body.slug, reusable: body.slug.startsWith("bad") }), {
      status: 201,
      headers: { "Content-Type": "application/json" },
    });
  };
  const client = new KasgateClient({ gatewayUrl: "https://gw-testnet.kasgate.app", apiKey: "kg_test", fetchImpl, resolver: publicResolver });
  const ok = await client.createPaymentLink({ slug: "shopify-abc-0123456789ab", title: "t", amountUsd: "10.00" });
  assert.equal(ok.ok, true);
  assert.equal(calls[0].url, "https://gw-testnet.kasgate.app/v1/pay/links");
  assert.equal(calls[0].init.headers.Authorization, "Bearer kg_test");
  const sent = JSON.parse(calls[0].init.body);
  assert.equal(sent.reusable, false);
  assert.equal(sent.amount_mode, "fixed");
  assert.equal(sent.fiat_amount, "10.00");
  const bad = await client.createPaymentLink({ slug: "bad-0123456789ab", title: "t", amountUsd: "10.00" });
  assert.equal(bad.ok, false);
  assert.equal((await client.createPaymentLink({ slug: "Bad Slug!", title: "t", amountUsd: "1.00" })).error, "invalid_slug");
  assert.throws(() => new KasgateClient({ gatewayUrl: "http://gw.kasgate.app", apiKey: "x" }));
});

test("shopify client: posts mutations to the shop's payments apps endpoint and classifies failures", async () => {
  const calls = [];
  let reply = { status: 200, body: { data: { paymentSessionResolve: { paymentSession: { id: "x" }, userErrors: [] } } } };
  const fetchImpl = async (url, init) => {
    calls.push({ url: String(url), init });
    return new Response(JSON.stringify(reply.body), { status: reply.status });
  };
  const client = new ShopifyClient({ tokens: { [SHOP]: "shpat_x" }, fetchImpl, resolver: publicResolver });
  assert.equal((await client.paymentSessionResolve(SHOP, "gid://shopify/PaymentSession/x")).ok, true);
  assert.equal(calls[0].url, `https://${SHOP}/payments_apps/api/2026-10/graphql`);
  assert.equal(calls[0].init.headers["X-Shopify-Access-Token"], "shpat_x");
  assert.match(JSON.parse(calls[0].init.body).query, /paymentSessionResolve/);

  await client.paymentSessionPending(SHOP, "gid://shopify/PaymentSession/x", { pendingExpiresAt: "2026-01-01T00:00:00Z" });
  assert.equal(JSON.parse(calls[1].init.body).variables.reason, "PARTNER_ACTION_REQUIRED");
  await client.paymentSessionReject(SHOP, "gid://shopify/PaymentSession/x", { code: "PROCESSING_ERROR", merchantMessage: "EXPIRED" });
  assert.deepEqual(JSON.parse(calls[2].init.body).variables.reason, { code: "PROCESSING_ERROR", merchantMessage: "EXPIRED" });

  reply = { status: 200, body: { data: { paymentSessionResolve: { paymentSession: null, userErrors: [{ message: "bad state" }] } } } };
  const ue = await client.paymentSessionResolve(SHOP, "gid://shopify/PaymentSession/x");
  assert.equal(ue.ok, false);
  assert.equal(ue.retryable, false);
  reply = { status: 503, body: {} };
  assert.equal((await client.paymentSessionResolve(SHOP, "gid://shopify/PaymentSession/x")).retryable, true);
  reply = { status: 401, body: {} };
  assert.equal((await client.paymentSessionResolve(SHOP, "gid://shopify/PaymentSession/x")).retryable, false);
  assert.equal((await client.paymentSessionResolve("evil.com", "gid://shopify/PaymentSession/x")).error, "invalid_shop_domain");
  assert.equal((await client.paymentSessionResolve("unknown.myshopify.com", "gid://shopify/PaymentSession/x")).error, "shop_not_configured");
});
