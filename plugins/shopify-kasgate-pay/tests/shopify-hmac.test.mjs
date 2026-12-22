import { test } from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { verifyShopifyHmac, computeShopifyHmac } from "../src/shopify-hmac.mjs";
import { startServer, postCompliance, shopifyHmac, SHOPIFY_SECRET, SHOP } from "./helpers.mjs";

const body = Buffer.from(JSON.stringify({ shop_id: 1, shop_domain: SHOP }));

test("shopify hmac: valid signature accepted", () => {
  assert.equal(verifyShopifyHmac(SHOPIFY_SECRET, computeShopifyHmac(SHOPIFY_SECRET, body), body), true);
});

test("shopify hmac: tampered body rejected", () => {
  const sig = computeShopifyHmac(SHOPIFY_SECRET, body);
  assert.equal(verifyShopifyHmac(SHOPIFY_SECRET, sig, Buffer.concat([body, Buffer.from(" ")])), false);
});

test("shopify hmac: wrong secret rejected", () => {
  assert.equal(verifyShopifyHmac(SHOPIFY_SECRET, computeShopifyHmac("other", body), body), false);
});

test("shopify hmac: missing / non-string header rejected", () => {
  assert.equal(verifyShopifyHmac(SHOPIFY_SECRET, undefined, body), false);
  assert.equal(verifyShopifyHmac(SHOPIFY_SECRET, "", body), false);
});

test("shopify hmac: wrong encoding rejected (hex, truncated, garbage, missing padding)", () => {
  const hex = createHmac("sha256", SHOPIFY_SECRET).update(body).digest("hex");
  const b64 = computeShopifyHmac(SHOPIFY_SECRET, body);
  for (const bad of [hex, b64.slice(0, 20), "!!!!", b64.replace(/=$/, ""), b64 + "A", Buffer.from(b64, "base64").toString("base64url")]) {
    assert.equal(verifyShopifyHmac(SHOPIFY_SECRET, bad, body), false, bad);
  }
});

test("shopify hmac: empty secret never verifies", () => {
  assert.equal(verifyShopifyHmac("", computeShopifyHmac("", body), body), false);
});

test("compliance endpoint: invalid HMAC returns 401, valid returns 200", async () => {
  const srv = await startServer();
  try {
    const payload = { shop_id: 1, shop_domain: SHOP, customer: { id: 5 }, orders_requested: [1] };
    assert.equal((await postCompliance(srv.base, "customers/data_request", payload, { secret: "wrong" })).status, 401);
    assert.equal((await postCompliance(srv.base, "customers/data_request", payload, { hmac: "" })).status, 401);
    const tampered = await fetch(`${srv.base}/webhooks/shopify/compliance`, {
      method: "POST",
      headers: { "X-Shopify-Topic": "customers/redact", "X-Shopify-Hmac-Sha256": shopifyHmac(SHOPIFY_SECRET, JSON.stringify(payload)) },
      body: JSON.stringify({ ...payload, shop_id: 2 }),
    });
    assert.equal(tampered.status, 401);
    const ok = await postCompliance(srv.base, "customers/data_request", payload);
    assert.equal(ok.status, 200);
    assert.equal(ok.headers, undefined);
  } finally {
    await srv.close();
  }
});
