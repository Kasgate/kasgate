import assert from "node:assert/strict";
import test from "node:test";
import {
  checkCreatePaymentLinkBody,
  checkCreatePublicLinkSessionBody,
  checkUpdatePaymentLinkBody,
  classifyLinkSessionConflict,
  formatCountdown,
  formatFiatDisplay,
  isValidLinkId,
  isValidLinkSlug,
  mergeSession,
  normalizeLinkSlug,
  paymentLinkPublicUrl,
  resolveDisplayState,
  sessionCountdownExpiry,
  sessionRequiredSompi,
  hasSignedReceipt,
  sessionSignedReceiptHref,
} from "./pay-links.ts";
import * as publicSessionsRoute from "../app/api/pay/links/public/[slug]/sessions/route.ts";
import { checkExportQuery, exportFileName } from "./pay-ops.ts";
import { proxyPayOpsJson } from "./server/pay-ops-proxy.ts";

test("payment link ID and slug validators reject traversal and invalid characters", () => {
  assert.equal(isValidLinkId("lnk_abc123"), true);
  assert.equal(isValidLinkId("../etc"), false);
  assert.equal(isValidLinkId("a"), false);

  assert.equal(isValidLinkSlug("coffee-shop-1"), true);
  assert.equal(isValidLinkSlug("bad/slug"), false);
  assert.equal(isValidLinkSlug(".."), false);
  assert.equal(isValidLinkSlug("a"), true);
  assert.equal(normalizeLinkSlug("Coffee-Shop"), "coffee-shop");
  assert.equal(isValidLinkSlug("coffee_shop"), false);
  assert.equal(isValidLinkSlug("coffee-"), false);
  assert.equal(isValidLinkSlug("-coffee"), false);
  assert.equal(normalizeLinkSlug("bad_slug"), null);
});

test("checkCreatePaymentLinkBody validates fixed and custom payment links", () => {
  const fixed = checkCreatePaymentLinkBody({
    title: "Espresso",
    amount_mode: "fixed",
    fiat_amount: "4.5",
    settlement_asset: "USDC",
    reusable: true,
  });
  assert.equal(fixed.ok, true);
  if (fixed.ok) {
    assert.equal(fixed.value.fiat_amount, "4.50");
    assert.equal(fixed.value.fiat_currency, "USD");
    assert.equal(fixed.value.settlement_asset, "USDC");
  }

  const custom = checkCreatePaymentLinkBody({
    title: "Tip jar",
    amount_mode: "custom",
    min_fiat_amount: "1",
    max_fiat_amount: "100.5",
    settlement_asset: "KAS",
    reusable: true,
  });
  assert.equal(custom.ok, true);
  if (custom.ok) {
    assert.equal(custom.value.min_fiat_amount, "1.00");
    assert.equal(custom.value.max_fiat_amount, "100.50");
  }

  assert.equal(checkCreatePaymentLinkBody({ title: "Bad", amount_mode: "fixed", fiat_amount: "0" }).ok, false);
  assert.equal(checkCreatePaymentLinkBody({ title: "Bad decimal", amount_mode: "fixed", fiat_amount: "12a50" }).ok, false);
  assert.equal(
    checkCreatePaymentLinkBody({ title: "Bad range", amount_mode: "custom", min_fiat_amount: "50", max_fiat_amount: "10" }).ok,
    false,
  );
  assert.equal(checkCreatePaymentLinkBody({ title: "Bad asset", amount_mode: "fixed", fiat_amount: "5", settlement_asset: "BTC" }).ok, false);
});

test("checkUpdatePaymentLinkBody and checkCreatePublicLinkSessionBody validate strictly", () => {
  const paused = checkUpdatePaymentLinkBody({ is_active: false });
  assert.equal(paused.ok, true);
  if (paused.ok) assert.deepEqual(paused.value, { is_active: false });
  assert.equal(checkUpdatePaymentLinkBody({ is_active: true }).ok, true);
  assert.equal(checkUpdatePaymentLinkBody({ is_active: "false" }).ok, false);
  assert.equal(checkUpdatePaymentLinkBody({ status: "inactive" }).ok, false);
  assert.equal(checkUpdatePaymentLinkBody({ status: "deleted" }).ok, false);
  assert.equal(checkUpdatePaymentLinkBody({}).ok, false);

  assert.equal(checkCreatePublicLinkSessionBody({}).ok, true);
  const s = checkCreatePublicLinkSessionBody({ fiat_amount: "12.5" });
  assert.equal(s.ok, true);
  if (s.ok) assert.equal(s.value.fiat_amount, "12.50");
  assert.equal(checkCreatePublicLinkSessionBody({ fiat_amount: "-5" }).ok, false);
});

test("paymentLinkPublicUrl, formatFiatDisplay, formatCountdown, and resolveDisplayState", () => {
  assert.equal(paymentLinkPublicUrl("coffee-shop", "https://kasgate.app"), "https://kasgate.app/pay/coffee-shop");
  assert.equal(paymentLinkPublicUrl("coffee-shop", "https://testnet.kasgate.app/"), "https://testnet.kasgate.app/pay/coffee-shop");
  assert.equal(formatFiatDisplay("12.5", "USD"), "$12.50 USD");
  assert.equal(formatCountdown(905), "15:05");
  assert.equal(formatCountdown(-10), "00:00");

  const now = Date.parse("2026-12-22T12:00:00Z");
  assert.equal(resolveDisplayState({ session_id: "s1", display_state: "ready_to_pay", expires_at: "2026-12-22T12:15:00Z" }, now), "ready_to_pay");
  assert.equal(resolveDisplayState({ session_id: "s1", display_state: "ready_to_pay", expires_at: "2026-12-22T11:59:00Z" }, now), "quote_expired");
  assert.equal(resolveDisplayState({ session_id: "s1", display_state: "underpaid", underpaid_sompi: "50000000" }, now), "underpaid");
  assert.equal(resolveDisplayState({ session_id: "s1", display_state: "payment_detected" }, now), "payment_detected");
  assert.equal(resolveDisplayState({ session_id: "s1", display_state: "confirmed" }, now), "confirmed");
});

test("checkExportQuery supports from, to, and asset=ALL|KAS|USDC|USDT", () => {
  const checked = checkExportQuery(new URLSearchParams("format=csv&from=2026-12-01&to=2026-12-22&asset=usdc"));
  assert.equal(checked.ok, true);
  if (checked.ok) {
    assert.equal(checked.value.path, "/v1/pay/export.csv");
    assert.equal(checked.value.query.from, "2026-12-01T00:00:00Z");
    assert.equal(checked.value.query.to, "2026-12-22T23:59:59Z");
    assert.equal(checked.value.query.asset, "USDC");
    assert.equal(exportFileName("csv", checked.value.query), "kasgate-pay-orders_2026-12-01_2026-12-22_usdc.csv");
  }

  const allJson = checkExportQuery(new URLSearchParams("format=json&asset=ALL"));
  assert.equal(allJson.ok, true);
  if (allJson.ok) {
    assert.equal(allJson.value.path, "/v1/pay/export.json");
    assert.equal(allJson.value.query.asset, "ALL");
  }

  assert.equal(checkExportQuery(new URLSearchParams("format=csv&asset=ETH")).ok, false);
  assert.equal(checkExportQuery(new URLSearchParams("format=csv&from=2026-12-22&to=2026-12-01")).ok, false);
});

test("proxyPayOpsJson handles GET array, PATCH, DELETE 204, and POST quote refresh cleanly", async () => {
  const listRes = await proxyPayOpsJson("/v1/pay/links", {
    bearer: "kgs_test",
    allowArray: true,
    baseUrl: "http://gateway.local",
    fetchImpl: async () => new Response(JSON.stringify([{ id: "lnk_1", slug: "coffee" }]), { status: 200 }),
  });
  assert.equal(listRes.status, 200);
  assert.deepEqual(await listRes.json(), [{ id: "lnk_1", slug: "coffee" }]);

  const patchRes = await proxyPayOpsJson("/v1/pay/links/lnk_1", {
    method: "PATCH",
    bearer: "kgs_test",
    body: { is_active: false },
    baseUrl: "http://gateway.local",
    fetchImpl: async (_url, init) => {
      assert.equal(init?.method, "PATCH");
      return new Response(JSON.stringify({ id: "lnk_1", status: "inactive", is_active: false }), { status: 200 });
    },
  });
  assert.equal(patchRes.status, 200);
  assert.deepEqual(await patchRes.json(), { id: "lnk_1", status: "inactive", is_active: false });

  const delRes = await proxyPayOpsJson("/v1/pay/links/lnk_1", {
    method: "DELETE",
    bearer: "kgs_test",
    baseUrl: "http://gateway.local",
    fetchImpl: async (_url, init) => {
      assert.equal(init?.method, "DELETE");
      return new Response(null, { status: 204 });
    },
  });
  assert.equal(delRes.status, 204);

  const refreshRes = await proxyPayOpsJson("/v1/pay/sessions/pay_123/refresh", {
    method: "POST",
    body: {},
    baseUrl: "http://gateway.local",
    fetchImpl: async () =>
      new Response(JSON.stringify({ session_id: "pay_123", display_state: "ready_to_pay", expires_at: "2026-12-22T12:30:00Z" }), {
        status: 200,
      }),
  });
  assert.equal(refreshRes.status, 200);
  assert.equal((await refreshRes.json()).display_state, "ready_to_pay");
});

test("checkCreatePublicLinkSessionBody validates optional buyer_refund_address", () => {
  const validAddr = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya";
  const okRes = checkCreatePublicLinkSessionBody({ fiat_amount: "15.00", buyer_refund_address: validAddr });
  assert.equal(okRes.ok, true);
  if (okRes.ok) assert.equal(okRes.value.buyer_refund_address, validAddr);

  const badRes = checkCreatePublicLinkSessionBody({ buyer_refund_address: "not-an-address" });
  assert.equal(checkCreatePublicLinkSessionBody({ settlement_asset: "USDC" }).ok, false);
  assert.equal(badRes.ok, false);
});

test("proxyPayOpsJson handles DELETE 200 returning deactivated payment link JSON", async () => {
  const del200 = await proxyPayOpsJson("/v1/pay/links/lnk_1", {
    method: "DELETE",
    bearer: "kgs_test",
    baseUrl: "http://gateway.local",
    fetchImpl: async (_url, init) => {
      assert.equal(init?.method, "DELETE");
      return new Response(JSON.stringify({ id: "lnk_1", slug: "coffee", status: "inactive" }), { status: 200 });
    },
  });
  assert.equal(del200.status, 200);
  assert.deepEqual(await del200.json(), { id: "lnk_1", slug: "coffee", status: "inactive" });
});

// ---- Round 3: H1 payload parsing against gateway (PR #154) session responses ----

const GW_DEPOSIT = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya";
const GW_TREASURY = "kaspatest:qrqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqd7yhv8p";

/** KAS link session as the gateway returns it from POST /v1/pay/links/public/{slug}/sessions (201). */
function gatewayKasSession(overrides = {}) {
  return {
    session_id: "pay_0123456789abcdef0123456789abcdef",
    status: "pending",
    network: "kaspa:testnet-10",
    merchant_id: "m_1",
    merchant_authenticated: true,
    item_name: "Coffee",
    sku: null,
    origin_url: null,
    amount_usd: "25.00",
    quoted_sompi: 25012345678,
    kas_usd_rate: "0.1000",
    kas_usd_rate_source: "oracle",
    settlement_asset: "KAS",
    settlement_chain: "kaspa",
    settlement_address: GW_DEPOSIT,
    rail: "kaspa_l1",
    deposit_address: GW_DEPOSIT,
    demo: false,
    created_at: "2026-12-22T09:00:00Z",
    created_at_daa: 123456,
    expires_at: "2026-12-22T09:15:00Z",
    settled_at: null,
    settlement_kind: null,
    txid: null,
    rate_locked_at: "2026-12-22T09:00:00Z",
    rate_expires_at: "2026-12-22T09:15:00Z",
    rate_lock_seconds: 900,
    stablecoin_settlement: null,
    display_state: "ready_to_pay",
    underpaid_sompi: 0,
    ...overrides,
  };
}

/** Stablecoin (USDC) link session: quoted_sompi mirrors total_buyer_sompi; 2 outputs when the protocol fee is non-zero. */
function gatewayStablecoinSession(overrides = {}) {
  const swapInput = 24800000000;
  const fee = 100000000;
  return gatewayKasSession({
    quoted_sompi: swapInput + fee,
    settlement_asset: "USDC",
    settlement_chain: "solana",
    rail: "stablecoin",
    expires_at: "2026-12-22T09:15:00Z",
    rate_expires_at: "2026-12-22T09:20:00Z",
    platform_fee_sompi: fee,
    stablecoin_settlement: {
      settlement_id: "scs_1",
      rail: "solana_usdc",
      status: "awaiting_deposit",
      deposit_address: GW_DEPOSIT,
      swap_input_sompi: swapInput,
      treasury_address: GW_TREASURY,
      protocol_fee_sompi: fee,
      total_buyer_sompi: swapInput + fee,
      outputs: [
        { role: "swap_deposit", address: GW_DEPOSIT, amount_sompi: swapInput },
        { role: "protocol_fee", address: GW_TREASURY, amount_sompi: fee },
      ],
      buyer_refund_address: GW_DEPOSIT,
      quote_expires_at: "2026-12-22T09:20:00Z",
    },
    ...overrides,
  });
}

test("sessionRequiredSompi reads quoted_sompi from a gateway KAS link session", () => {
  const s = gatewayKasSession();
  for (const legacy of ["amount_sompi", "total_sompi", "kas_amount"]) assert.equal(legacy in s, false);
  assert.equal(sessionRequiredSompi(s), 25012345678n);
  assert.equal(sessionRequiredSompi(gatewayKasSession({ quoted_sompi: "25012345678" })), 25012345678n);
  assert.equal(sessionRequiredSompi(gatewayKasSession({ quoted_sompi: 9007199254740993 })), null); // unsafe JSON number
});

test("sessionRequiredSompi falls back to stablecoin_settlement.total_buyer_sompi", () => {
  const s = gatewayStablecoinSession({ quoted_sompi: null });
  assert.equal(s.stablecoin_settlement.total_buyer_sompi, 24900000000);
  assert.equal(sessionRequiredSompi(s), 24900000000n);
  const missing = gatewayStablecoinSession();
  delete missing.quoted_sompi;
  assert.equal(sessionRequiredSompi(missing), 24900000000n);
  // quoted_sompi wins when present (gateway sets it to total_buyer_sompi for stablecoin sessions)
  assert.equal(sessionRequiredSompi(gatewayStablecoinSession()), 24900000000n);
});

test("sessionRequiredSompi sums the 2-output stablecoin settlement (swap deposit + protocol fee)", () => {
  const s = gatewayStablecoinSession({ quoted_sompi: null });
  s.stablecoin_settlement = { ...s.stablecoin_settlement, total_buyer_sompi: null };
  assert.equal(s.stablecoin_settlement.outputs.length, 2);
  assert.equal(sessionRequiredSompi(s), 24800000000n + 100000000n);
  // 1-output settlement (zero protocol fee)
  const one = gatewayStablecoinSession({ quoted_sompi: null });
  one.stablecoin_settlement = {
    ...one.stablecoin_settlement,
    total_buyer_sompi: null,
    outputs: [{ role: "swap_deposit", address: GW_DEPOSIT, amount_sompi: "24800000000" }],
  };
  assert.equal(sessionRequiredSompi(one), 24800000000n);
  // malformed output -> null rather than a wrong total
  const bad = gatewayStablecoinSession({ quoted_sompi: null });
  bad.stablecoin_settlement = {
    ...bad.stablecoin_settlement,
    total_buyer_sompi: null,
    outputs: [{ role: "swap_deposit", address: GW_DEPOSIT, amount_sompi: 24800000000 }, { role: "protocol_fee", address: GW_TREASURY }],
  };
  assert.equal(sessionRequiredSompi(bad), null);
  assert.equal(sessionRequiredSompi(gatewayKasSession({ quoted_sompi: 0 })), null);
  assert.equal(sessionRequiredSompi(null), null);
});

test("mergeSession keeps the refreshed quoted_sompi and does not let a sparse poll wipe it", () => {
  const prev = gatewayKasSession();
  const refreshed = gatewayKasSession({ quoted_sompi: 24700000001, expires_at: "2026-12-22T09:30:00Z", rate_expires_at: "2026-12-22T09:30:00Z" });
  const merged = mergeSession(prev, refreshed);
  assert.equal(merged.quoted_sompi, 24700000001);
  assert.equal(sessionRequiredSompi(merged), 24700000001n);
  assert.equal(merged.expires_at, "2026-12-22T09:30:00Z");

  const sparsePoll = { session_id: prev.session_id, status: "pending", display_state: "ready_to_pay" };
  const polled = mergeSession(merged, sparsePoll);
  assert.equal(polled.quoted_sompi, 24700000001);
  assert.equal(sessionRequiredSompi(polled), 24700000001n);

  const stable = gatewayStablecoinSession();
  const stablePoll = mergeSession(stable, { session_id: stable.session_id, display_state: "payment_detected", stablecoin_settlement: null });
  assert.equal(stablePoll.stablecoin_settlement.total_buyer_sompi, 24900000000);
  assert.equal(sessionRequiredSompi(stablePoll), 24900000000n);

  const other = gatewayKasSession({ session_id: "pay_ffffffffffffffffffffffffffffffff", quoted_sompi: 5 });
  assert.equal(mergeSession(prev, other), other);
});

test("sessionCountdownExpiry prefers expires_at over rate_expires_at", () => {
  assert.equal(sessionCountdownExpiry(gatewayStablecoinSession()), "2026-12-22T09:15:00Z");
  assert.equal(sessionCountdownExpiry(gatewayStablecoinSession({ expires_at: null })), "2026-12-22T09:20:00Z");
  const noRate = gatewayStablecoinSession({ expires_at: null, rate_expires_at: null });
  assert.equal(sessionCountdownExpiry(noRate), "2026-12-22T09:20:00Z");
  assert.equal(sessionCountdownExpiry(null), null);
});

test("classifyLinkSessionConflict separates pay_link_session_open from pay_link_completed", () => {
  assert.equal(classifyLinkSessionConflict(409, "pay_link_completed", "this single-use payment link has already been paid"), "completed");
  assert.equal(classifyLinkSessionConflict(409, "pay_link_session_open", "a checkout for this single-use payment link is already open"), "session_open");
  assert.equal(classifyLinkSessionConflict(409, "stablecoin_payout_address_unavailable", "no payout address"), null);
  assert.equal(classifyLinkSessionConflict(409, "session_not_refreshable", "not refreshable"), null);
  assert.equal(classifyLinkSessionConflict(410, "pay_link_completed", ""), null);
  // no code: fall back to the gateway message, never to "already paid" for an open checkout
  assert.equal(classifyLinkSessionConflict(409, undefined, "a checkout for this single-use payment link is already open"), "session_open");
  assert.equal(classifyLinkSessionConflict(409, undefined, "this single-use payment link has already been paid"), "completed");
  assert.equal(classifyLinkSessionConflict(409, undefined, "conflict"), null);
});

// ---- Round 3: public session POST body handling ----

function streamBody(chunks) {
  const enc = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const c of chunks) controller.enqueue(enc.encode(c));
      controller.close();
    },
  });
}

async function postPublicSession(body, headers = {}) {
  const init = { method: "POST", headers: { "Content-Type": "application/json", ...headers } };
  if (body !== undefined) {
    init.body = body;
    init.duplex = "half";
  }
  const req = new Request("http://localhost/api/pay/links/public/coffee/sessions", init);
  return publicSessionsRoute.POST(req, { params: Promise.resolve({ slug: "coffee" }) });
}

test("public link session POST returns 400 on malformed JSON with or without Content-Length", async () => {
  const noLen = await postPublicSession(streamBody(["{not json"]));
  assert.equal(noLen.status, 400);
  const withLen = await postPublicSession("{not json", { "Content-Length": "9" });
  assert.equal(withLen.status, 400);
  const badUtf8 = await postPublicSession(new Uint8Array([0x7b, 0xff, 0x7d]));
  assert.equal(badUtf8.status, 400);
});

test("public link session POST enforces a streaming 8 KB body cap with 413", async () => {
  const big = JSON.stringify({ fiat_amount: "1".padEnd(9000, "0") });
  const declared = await postPublicSession(big, { "Content-Length": String(big.length) });
  assert.equal(declared.status, 413);
  const streamed = await postPublicSession(streamBody([big.slice(0, 5000), big.slice(5000)]));
  assert.equal(streamed.status, 413);
  const exactly = "{" + " ".repeat(8192 - 2) + "}";
  assert.equal(new TextEncoder().encode(exactly).byteLength, 8192);
  const atCap = await postPublicSession(streamBody([exactly]));
  assert.notEqual(atCap.status, 413);
  assert.notEqual(atCap.status, 400);
});

test("public link session POST treats an empty or whitespace-only body as {}", async () => {
  for (const body of [undefined, "", "   \n"]) {
    const res = await postPublicSession(body === undefined ? undefined : streamBody([body]));
    assert.notEqual(res.status, 400, "empty body must not be rejected as malformed: " + JSON.stringify(body));
    assert.notEqual(res.status, 413);
  }
});

const RECEIPT_TXID = "AB".repeat(32);
const SIGNED_RECEIPT = { scheme: "kasgate-receipt-v1", signature: "cd".repeat(64), txid: RECEIPT_TXID.toLowerCase() };

test("hasSignedReceipt is true only for a non-empty receipt object or string", () => {
  assert.equal(hasSignedReceipt({ receipt: SIGNED_RECEIPT }), true);
  assert.equal(hasSignedReceipt({ receipt: "signed" }), true);
  assert.equal(hasSignedReceipt({ receipt: null }), false);
  assert.equal(hasSignedReceipt({ receipt: undefined }), false);
  assert.equal(hasSignedReceipt({}), false);
  assert.equal(hasSignedReceipt({ receipt: {} }), false);
  assert.equal(hasSignedReceipt({ receipt: "" }), false);
  assert.equal(hasSignedReceipt({ receipt: "   " }), false);
  assert.equal(hasSignedReceipt({ receipt: [] }), false);
  assert.equal(hasSignedReceipt(null), false);
  assert.equal(hasSignedReceipt(undefined), false);
});

test("sessionSignedReceiptHref links only when a signed receipt and a 64-hex txid are present", () => {
  const lower = RECEIPT_TXID.toLowerCase();
  assert.equal(sessionSignedReceiptHref({ receipt: SIGNED_RECEIPT, txid: RECEIPT_TXID }), "/v1/receipts/" + lower);
  assert.equal(sessionSignedReceiptHref({ receipt: SIGNED_RECEIPT, txid: null, kas_tx_id: lower }), "/v1/receipts/" + lower);
  // receipt null or omitted: no link, while the confirmed txid itself stays available to render.
  const noReceipt = { receipt: null, txid: lower, display_state: "confirmed" };
  assert.equal(sessionSignedReceiptHref(noReceipt), null);
  assert.equal(noReceipt.txid, lower);
  assert.equal(sessionSignedReceiptHref({ txid: lower }), null);
  assert.equal(sessionSignedReceiptHref({ receipt: {}, txid: lower }), null);
  assert.equal(sessionSignedReceiptHref({ receipt: "", txid: lower }), null);
  // receipt present but txid invalid or missing.
  assert.equal(sessionSignedReceiptHref({ receipt: SIGNED_RECEIPT, txid: "not-a-txid" }), null);
  assert.equal(sessionSignedReceiptHref({ receipt: SIGNED_RECEIPT, txid: lower.slice(1) }), null);
  assert.equal(sessionSignedReceiptHref({ receipt: SIGNED_RECEIPT, txid: null }), null);
  assert.equal(sessionSignedReceiptHref(null), null);
});

test("mergeSession keeps an attached receipt across sparse polls and honours an explicit null", () => {
  const settled = gatewayKasSession({ status: "settled", display_state: "confirmed", txid: "ab".repeat(32), receipt: SIGNED_RECEIPT });
  const sparse = mergeSession(settled, { session_id: settled.session_id, display_state: "confirmed" });
  assert.deepEqual(sparse.receipt, SIGNED_RECEIPT);
  assert.equal(sessionSignedReceiptHref(sparse), "/v1/receipts/" + "ab".repeat(32));

  const explicitNull = mergeSession(settled, { session_id: settled.session_id, display_state: "confirmed", receipt: null });
  assert.equal(explicitNull.receipt, null);
  assert.equal(sessionSignedReceiptHref(explicitNull), null);

  const attachedLater = mergeSession(gatewayKasSession({ receipt: null }), settled);
  assert.deepEqual(attachedLater.receipt, SIGNED_RECEIPT);
});

test("checkout and POS gate the signed receipt link on the attached receipt", async () => {
  const { readFile } = await import("node:fs/promises");
  for (const file of ["../components/pay-v2-checkout.tsx", "../components/pos-counter.tsx"]) {
    const src = await readFile(new URL(file, import.meta.url), "utf8");
    assert.match(src, /sessionSignedReceiptHref\(/, file + " must use sessionSignedReceiptHref");
    assert.doesNotMatch(src, /\/v1\/receipts\/" \+ encodeURIComponent/, file + " must not build the receipt link from the txid alone");
  }
});

test("/pay and /docs/pay showcase Pay Links, In-Person POS, WooCommerce and Shopify with the right links", async () => {
  const { readFile } = await import("node:fs/promises");
  const surfaces = await readFile(new URL("../components/pay-surfaces.tsx", import.meta.url), "utf8");
  for (const page of ["../app/pay/page.tsx", "../app/docs/pay/page.tsx"]) {
    const src = await readFile(new URL(page, import.meta.url), "utf8");
    assert.match(src, /<PaySurfaces[ />]/, page + " renders the merchant surfaces showcase");
  }
  assert.match(surfaces, /href: STORE_ONBOARDING_PATH,\s*cta: "Create a Pay Link"/);
  assert.match(surfaces, /const href = id === "pay-links" \? merchantHref : surfaceHref;/);
  assert.match(surfaces, /href: "\/pos",\s*cta: "Open In-Person POS"/);
  assert.ok(!surfaces.includes('"/pay/pos"'), "POS links to /pos, not /pay/pos");
  assert.match(surfaces, /id: "woocommerce",[\s\S]*?href: "\/docs\/woocommerce",\s*cta: "WooCommerce install guide",\s*external: false,/);
  assert.match(surfaces, /id: "shopify",[\s\S]*?href: "\/docs\/shopify",\s*cta: "Shopify setup guide",\s*external: false,/);
  assert.ok(surfaces.includes('{ id: "woocommerce", label: "WooCommerce", href: "/docs/woocommerce",'), "WooCommerce chip links to the on-site guide");
  assert.ok(surfaces.includes('{ id: "shopify", label: "Shopify", href: "/docs/shopify",'), "Shopify chip links to the on-site guide");
  const surfaceLinks = surfaces.slice(surfaces.indexOf("const SURFACES"), surfaces.indexOf("type Highlight")) + surfaces.slice(surfaces.indexOf("const HIGHLIGHTS"), surfaces.indexOf("export function PaySuiteHighlights"));
  assert.doesNotMatch(surfaceLinks, /github\.com|PLUGIN_URL/, "merchant cards and chips no longer send store owners to GitHub");
  assert.match(surfaces, /<a href=\{href\} target="_blank" rel="noopener noreferrer"/, "external plugin links open safely in a new tab");
  for (const title of ["Pay Links", "In-Person POS", "WooCommerce", "Shopify"]) assert.ok(surfaces.includes('title: "' + title + '"'), title);
  assert.match(surfaces, /grid min-w-0 gap-4 md:grid-cols-2/, "showcase is one column on mobile and two on desktop");
  const copy = surfaces.slice(surfaces.indexOf("const SURFACES"), surfaces.indexOf("export function PaySurfaces"));
  assert.doesNotMatch(copy, /[\u2013\u2014]/, "showcase copy has no em or en dashes");
  assert.doesNotMatch(copy, /partner|commission|https?:\/\/(?!github\.com\/Kasgate)/i, "showcase copy stays generic and links only to the KasGate repository");
  const pay = await readFile(new URL("../app/pay/page.tsx", import.meta.url), "utf8");
  const header = pay.slice(pay.indexOf('<div className="flex flex-wrap items-center gap-2">'), pay.indexOf("data-product-brand"));
  assert.ok(header.includes("Kaspa mainnet") && !/beta/i.test(header), "/pay header badge no longer says Beta");
});

test("KasGate Pay suite strip on / and /pay lists every capability with inline Shopify and WooCommerce logos", async () => {
  const { readFile } = await import("node:fs/promises");
  const surfaces = await readFile(new URL("../components/pay-surfaces.tsx", import.meta.url), "utf8");
  {
    const src = await readFile(new URL("../app/pay/page.tsx", import.meta.url), "utf8");
    assert.ok(src.includes("<PaySuiteHighlights"), "../app/pay/page.tsx renders the KasGate Pay suite strip");
  }
  {
    const home = await readFile(new URL("../app/page.tsx", import.meta.url), "utf8");
    assert.ok(!home.includes("<PaySuiteHighlights"), "homepage no longer repeats the KasGate Pay suite strip");
    assert.ok(!home.includes("data-home-pay-suite"), "redundant lower KasGate Pay pitch card is removed");
    assert.ok(!home.includes("for online stores, invoices, and in-person sales"), "legacy lower KasGate Pay heading is removed");
    const choose = home.slice(home.indexOf("data-choose-path"), home.indexOf("data-product-cards"));
    assert.equal((choose.match(/Explore KasGate Pay/g) || []).length, 1, "Choose Your Path pitches KasGate Pay once");
    assert.ok(choose.includes("Buy KAS by card") && choose.includes("BIP 340 signed receipts"), "top store card carries the compact pills");
  }
  for (const label of ["Pay Links", "In-Person POS", "One-line HTML embed (auto.js)", "WooCommerce", "Shopify", "Direct KAS and USDC/USDT multi-chain settlement", "Buy KAS by card", "Cash out KAS", "Merchant Dashboard", "BIP-340 signed receipts"]) {
    assert.ok(surfaces.includes('label: "' + label + '"'), label);
  }
  assert.match(surfaces, /export function ShopifyLogo/);
  assert.match(surfaces, /export function WooCommerceLogo/);
  assert.ok(surfaces.includes('fill="#95BF46"') && surfaces.includes('fill="#5E8E3E"') && surfaces.includes('fill="#7F54B3"'), "brand colours");
  assert.equal((surfaces.match(/aria-hidden="true"/g) || []).length >= 2, true, "logos are decorative");
  assert.doesNotMatch(surfaces, /<img|url\(http/, "logos are inline SVG, never hotlinked");
  assert.ok(!surfaces.includes("lucide-react\";\nimport { ArrowRight, ExternalLink, Link2, ShoppingBag"), "no generic shopping icons");
  assert.doesNotMatch(surfaces, /ShoppingBag|ShoppingCart/, "generic shopping icons replaced by brand logos");
  for (const file of ["../app/page.tsx", "../app/pay/page.tsx", "../app/docs/pay/page.tsx", "../components/pay-surfaces.tsx"]) {
    const src = await readFile(new URL(file, import.meta.url), "utf8");
    const visible = src.replace(/PaySessionV2|pay-v2|PayV2/g, "");
    assert.doesNotMatch(visible, /KasGate Pay v2/i, file + " calls it simply KasGate Pay");
  }
});
