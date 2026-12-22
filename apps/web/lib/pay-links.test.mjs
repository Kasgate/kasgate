import assert from "node:assert/strict";
import test from "node:test";
import {
  checkCreatePaymentLinkBody,
  checkCreatePublicLinkSessionBody,
  checkUpdatePaymentLinkBody,
  formatCountdown,
  formatFiatDisplay,
  isValidLinkId,
  isValidLinkSlug,
  normalizeLinkSlug,
  paymentLinkPublicUrl,
  resolveDisplayState,
} from "./pay-links.ts";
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
