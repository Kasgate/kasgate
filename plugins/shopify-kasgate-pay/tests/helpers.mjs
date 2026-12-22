import { createHmac } from "node:crypto";
import { loadConfig } from "../src/config.mjs";
import { MemoryStore } from "../src/store.mjs";
import { createBridgeServer } from "../src/server.mjs";
import { signatureHeader } from "../src/kasgate-signature.mjs";

export const SECRET = "whsec_test_secret_0123456789";
export const SHOPIFY_SECRET = "shpss_test_app_secret";
export const SHOP = "kasgate-test-shop.myshopify.com";
export const START_SECRET = "start_secret_for_tests_0123";

export function testConfig(overrides = {}) {
  const cfg = loadConfig({
    KASGATE_NETWORK: "testnet",
    KASGATE_API_KEY: "kg_test_key",
    KASGATE_WEBHOOK_SECRET: SECRET,
    SHOPIFY_API_KEY: "api_key",
    SHOPIFY_API_SECRET: SHOPIFY_SECRET,
    SHOPIFY_SHOP_DOMAIN: SHOP,
    SHOPIFY_ACCESS_TOKEN: "shpat_test_token",
    SHOPIFY_START_SECRET: START_SECRET,
  });
  return Object.assign(cfg, overrides);
}

export function fakeKasgate() {
  const calls = [];
  return {
    calls,
    fail: false,
    async createPaymentLink(args) {
      calls.push(args);
      if (this.fail) return { ok: false, status: 503, data: null, error: "gateway_http_503" };
      return { ok: true, status: 201, data: { id: "11111111-2222-3333-4444-555555555555", slug: args.slug, reusable: false }, error: null };
    },
  };
}

export function fakeShopify(result = { ok: true }) {
  const calls = [];
  const record = (name) => async (...args) => {
    calls.push({ name, args });
    return typeof result === "function" ? result(name) : result;
  };
  return {
    calls,
    paymentSessionPending: record("pending"),
    paymentSessionResolve: record("resolve"),
    paymentSessionReject: record("reject"),
  };
}

export async function startServer(opts = {}) {
  const config = opts.config || testConfig();
  const store = opts.store || new MemoryStore();
  const kasgate = opts.kasgate || fakeKasgate();
  const shopify = opts.shopify || fakeShopify();
  const clock = opts.clock || { now: Date.now() };
  const server = createBridgeServer({ config, store, kasgate, shopify, now: () => clock.now });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  return {
    base, config, store, kasgate, shopify, clock,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

export function startPayload(overrides = {}) {
  return {
    id: "u0nwmSrNntjIWozmNslK5Tlq",
    gid: "gid://shopify/PaymentSession/u0nwmSrNntjIWozmNslK5Tlq",
    group: "rZNvy+1jH6Z+BcPqA5U5BSIcnUavBha3C63xBalm+xE=",
    amount: "123.45",
    currency: "USD",
    test: true,
    merchant_locale: "en",
    payment_method: { type: "offsite", data: { cancel_url: `https://${SHOP}/checkouts/abc` } },
    proposed_at: "2026-07-13T00:00:00Z",
    kind: "sale",
    customer: { email: "buyer@example.com" },
    ...overrides,
  };
}

export async function postStart(base, payload, shop = SHOP, extraHeaders = {}) {
  const res = await fetch(`${base}/shopify/payments/start`, {
    method: "POST",
    headers: (() => {
      const auth = START_SECRET ? { "X-KasGate-Start-Secret": START_SECRET } : {};
      const h = { "Content-Type": "application/json", "Shopify-Shop-Domain": shop, "Shopify-Request-Id": "r1", "Shopify-Api-Version": "2026-10", ...auth, ...extraHeaders };
      for (const k of Object.keys(h)) if (h[k] === undefined) delete h[k];
      return h;
    })(),
    body: typeof payload === "string" ? payload : JSON.stringify(payload),
  });
  return { status: res.status, headers: res.headers, json: await res.json().catch(() => null) };
}

let counter = 0;
export function envelope(type, data, { network = "kaspa:testnet-10", id } = {}) {
  counter += 1;
  return {
    id: id || `evt_${counter.toString(16).padStart(32, "0")}`,
    type,
    api_version: "2.12",
    created_at: new Date().toISOString(),
    merchant_id: "m-1",
    network,
    livemode: network === "kaspa:mainnet",
    data,
  };
}

export async function postKasgate(base, event, { secret = SECRET, t = Math.floor(Date.now() / 1000), previous = [], headers = {}, signature, networkHeader } = {}) {
  const body = typeof event === "string" ? event : JSON.stringify(event);
  const sig = signature ?? signatureHeader(secret, t, body, previous);
  const res = await fetch(`${base}/webhooks/kasgate`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-KasGate-Signature": sig,
      "X-KasGate-Timestamp": String(t),
      "X-KasGate-Network": networkHeader ?? (typeof event === "object" ? event.network : "kaspa:testnet-10"),
      ...headers,
    },
    body,
  });
  return { status: res.status, json: await res.json().catch(() => null) };
}

export function shopifyHmac(secret, body) {
  return createHmac("sha256", secret).update(body).digest("base64");
}

export async function postCompliance(base, topic, payload, { secret = SHOPIFY_SECRET, hmac, webhookId } = {}) {
  const body = typeof payload === "string" ? payload : JSON.stringify(payload);
  const res = await fetch(`${base}/webhooks/shopify/compliance`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Shopify-Topic": topic, "X-Shopify-Hmac-Sha256": hmac ?? shopifyHmac(secret, body), ...(webhookId ? { "X-Shopify-Webhook-Id": webhookId } : {}) },
    body,
  });
  return { status: res.status, json: await res.json().catch(() => null) };
}

export function linkData(slug, overrides = {}) {
  return {
    session_id: "pay_" + "a".repeat(32),
    order_id: `link-${slug}`,
    network: "kaspa:testnet-10",
    status: "settled",
    rail: "kas:kaspa",
    demo: false,
    amount_usd: "123.45",
    kas_tx_id: "b".repeat(64),
    ...overrides,
  };
}
