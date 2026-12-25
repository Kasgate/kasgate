import assert from "node:assert/strict";
import test from "node:test";
import {
  computeGuidedOnboarding,
  isGuidedOnboardingPayoutSaved,
  guidedOnboardingStorageKey,
  parseStoredOnboardingPrefs,
  serializeStoredOnboardingPrefs,
} from "./onboarding-checklist.ts";

test("shows checklist for a brand new merchant with 0 pay links, 0 endpoints, and no payout address", () => {
  const state = computeGuidedOnboarding({
    chosenPath: null,
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(state.visible, true);
  assert.equal(state.allDone, false);
  assert.equal(state.completedCount, 0);
  assert.equal(state.totalCount, 3);
  assert.deepEqual(
    state.steps.map((s) => s.done),
    [false, false, false],
  );
  assert.equal(state.steps[1].targetHash, "#dash-payout");
  assert.equal(state.steps[2].targetHash, "#dash-pay");
});

test("choosing Store or API path marks step 1 complete and tailors step 3 target tab", () => {
  const storeState = computeGuidedOnboarding({
    chosenPath: "store",
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(storeState.steps[0].done, true);
  assert.equal(storeState.completedCount, 1);
  assert.equal(storeState.steps[2].targetHash, "#dash-pay");

  const apiState = computeGuidedOnboarding({
    chosenPath: "api",
    payoutConfigured: true,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(apiState.steps[0].done, true);
  assert.equal(apiState.steps[1].done, true);
  assert.equal(apiState.steps[2].done, false);
  assert.equal(apiState.completedCount, 2);
  assert.equal(apiState.steps[2].targetHash, "#dash-endpoints");
});

test("hides checklist automatically once all 3 steps are done or when dismissed", () => {
  const doneStore = computeGuidedOnboarding({
    chosenPath: "store",
    payoutConfigured: true,
    payLinksCount: 1,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(doneStore.allDone, true);
  assert.equal(doneStore.visible, false);

  const doneApi = computeGuidedOnboarding({
    chosenPath: "api",
    payoutConfigured: true,
    payLinksCount: 0,
    endpointsCount: 2,
    dismissed: false,
  });
  assert.equal(doneApi.allDone, true);
  assert.equal(doneApi.visible, false);

  const dismissed = computeGuidedOnboarding({
    chosenPath: null,
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: true,
  });
  assert.equal(dismissed.visible, false);
});

test("storage key and preference serialization handle bad input safely", () => {
  assert.equal(guidedOnboardingStorageKey("m_123"), "kasgate_guided_onboarding_v1_m_123");
  assert.equal(guidedOnboardingStorageKey(null), "kasgate_guided_onboarding_v1");

  const raw = serializeStoredOnboardingPrefs({ dismissed: false, chosenPath: "api" });
  assert.deepEqual(parseStoredOnboardingPrefs(raw), { dismissed: false, chosenPath: "api" });
  assert.deepEqual(parseStoredOnboardingPrefs("not-json"), { dismissed: false, chosenPath: null });
  assert.deepEqual(parseStoredOnboardingPrefs(null), { dismissed: false, chosenPath: null });
});


import { readFileSync } from "node:fs";
import {
  persistOnboardingPathChoice,
  resolveStoredOnboardingPrefs,
} from "./onboarding-checklist.ts";
import {
  describeMerchantEmailError,
  mapGatewayEmailStatus,
  validateEmailOtpCode,
  validateMerchantEmailInput,
} from "./merchant-email.ts";

const webSrc = (rel) => readFileSync(new URL("../" + rel, import.meta.url), "utf8");

test("resolveStoredOnboardingPrefs falls back to generic /onboarding path choice so dashboard Step 1 is pre-marked done", () => {
  const store = new Map();
  const fakeStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => {
      store.set(k, v);
    },
  };
  persistOnboardingPathChoice(fakeStorage, "store");
  const resolved = resolveStoredOnboardingPrefs(
    fakeStorage.getItem(guidedOnboardingStorageKey("m_123")),
    fakeStorage.getItem(guidedOnboardingStorageKey(null)),
  );
  assert.equal(resolved.chosenPath, "store");
  assert.equal(resolved.dismissed, false);
  const state = computeGuidedOnboarding({
    chosenPath: resolved.chosenPath,
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: resolved.dismissed,
  });
  assert.equal(state.steps[0].done, true);
  assert.equal(state.completedCount, 1);
});

test("merchant-email validation and error mapping cover BFF contracts cleanly", () => {
  assert.deepEqual(validateMerchantEmailInput("  Owner@Store.COM "), { ok: true, email: "owner@store.com" });
  assert.equal(validateMerchantEmailInput("not-an-email").ok, false);
  assert.equal(validateMerchantEmailInput("").ok, false);

  assert.deepEqual(validateEmailOtpCode(" 123456 "), { ok: true, code: "123456" });
  assert.equal(validateEmailOtpCode("12345").ok, false);
  assert.equal(validateEmailOtpCode("abcdef").ok, false);

  assert.equal(mapGatewayEmailStatus(404)?.status, 503);
  assert.equal(mapGatewayEmailStatus(404)?.code, "email_delivery_unavailable");
  assert.equal(mapGatewayEmailStatus(405)?.status, 503);
  assert.equal(mapGatewayEmailStatus(409), null);

  assert.match(describeMerchantEmailError(409, "email_already_registered"), /already registered/i);
  assert.match(describeMerchantEmailError(401, "invalid_or_expired_code"), /invalid or expired/i);
  assert.match(describeMerchantEmailError(429), /too many/i);
  assert.match(describeMerchantEmailError(503, "email_delivery_unavailable"), /temporarily unavailable/i);
});

test("merchant email BFF routes enforce requireSession, input validation, and graceful 503 fallback", () => {
  const reqRoute = webSrc("app/api/merchant/email/request/route.ts");
  const verRoute = webSrc("app/api/merchant/email/verify/route.ts");
  for (const [name, src] of [["request", reqRoute], ["verify", verRoute]]) {
    assert.ok(src.includes("requireSession(request)"), name + " enforces session + CSRF");
    assert.ok(src.includes("mapGatewayEmailStatus"), name + " maps 404/405 to 503");
    assert.ok(src.includes("fromGatewayFailure(result)"), name + " passes gateway errors cleanly");
  }
  assert.ok(reqRoute.includes("/api/merchant/email/request"));
  assert.ok(verRoute.includes("/api/merchant/email/verify"));
  assert.ok(verRoute.includes("validateEmailOtpCode"));
});

test("store onboarding, dashboard checklist, nav, and pay links UX conversion fixes stay intact", () => {
  const checklist = webSrc("components/dashboard-onboarding-checklist.tsx");
  assert.ok(!checklist.includes('<span className="truncate">Store / Checkout</span>'), "no mobile truncation on Store / Checkout");

  const mobileNav = webSrc("components/mobile-nav.tsx");
  assert.ok(mobileNav.includes("whitespace-nowrap rounded-md px-2.5 py-2"), "Sign in stays single line on desktop");

  const wizard = webSrc("components/onboarding-wizard.tsx");
  assert.ok(wizard.includes("collapseManual={!isApiSeller}"), "store path hides manual hex proof behind Advanced");
  assert.ok(wizard.includes("Shown to customers on your checkout page"), "store path removes directory endpoint jargon");
  assert.ok(wizard.includes("Sign in with Passkey (existing device)"), "passkey marked for existing device");
  assert.ok(wizard.includes("AbortController"), "passkey has timeout/cancel recovery");

  const login = webSrc("components/login-form.tsx");
  assert.ok(login.includes("Sign in with Passkey (existing device)"));
  assert.ok(login.includes("AbortController"));

  const payLinks = webSrc("components/payment-links-panel.tsx");
  assert.ok(!payLinks.includes('useState("12.50")'), "new Pay Link amount is blank by default");
  assert.ok(payLinks.includes('useState("")'));
  assert.ok(payLinks.includes("Deactivate"));
  assert.ok(!payLinks.includes('aria-label={"Delete " + link.title}'));

  const woo = webSrc("app/docs/woocommerce/page.tsx");
  assert.ok(woo.includes('href="/downloads/woocommerce-kasgate-pay.zip"'));
  assert.ok(woo.includes('download="woocommerce-kasgate-pay.zip"'));

  const shopify = webSrc("app/docs/shopify/page.tsx");
  assert.ok(shopify.includes("shopify-quick-start"));
  assert.ok(shopify.includes("Advanced / Custom Developer Integration"));
  assert.ok(shopify.indexOf("shopify-quick-start") < shopify.indexOf("Advanced / Custom Developer Integration"));
});

test("store path step 2 asks for a payout address while the API path keeps its Kaspa wording", () => {
  const store = computeGuidedOnboarding({
    chosenPath: "store",
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(store.steps[1].title, "Save your payout address");
  assert.equal(
    store.steps[1].description,
    "Choose Kaspa (KAS), USDC on Base, or USDT on Base, BNB, or Solana in Payout Setup.",
  );
  for (const text of [store.steps[1].title, store.steps[1].description]) {
    assert.ok(!/[\u2013\u2014]/.test(text), "no em or en dashes");
    assert.ok(!/\s-\s|\w-\w/.test(text), "no prose hyphens");
  }

  for (const chosenPath of ["api", null]) {
    const other = computeGuidedOnboarding({
      chosenPath,
      payoutConfigured: false,
      payLinksCount: 0,
      endpointsCount: 0,
      dismissed: false,
    });
    assert.equal(other.steps[1].title, "Save your Kaspa receive address");
    assert.equal(other.steps[1].description, "Add your Kaspa address so every payment settles straight to your wallet.");
  }
});

test("step 2 is done when either the Kaspa address or the payout settlement address is saved", () => {
  const baseInput = {
    chosenPath: "store",
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  };

  const kaspaOnly = computeGuidedOnboarding({
    ...baseInput,
    kaspaAddress: "kaspa:qptestkaspaaddress",
    settlementAddress: null,
  });
  assert.equal(kaspaOnly.steps[1].done, true);

  const settlementOnly = computeGuidedOnboarding({
    ...baseInput,
    kaspaAddress: null,
    settlementAddress: "0x1111111111111111111111111111111111111111",
  });
  assert.equal(settlementOnly.steps[1].done, true);

  const settlementWithEmptyKaspa = computeGuidedOnboarding({
    ...baseInput,
    kaspaAddress: "",
    settlementAddress: "0x1111111111111111111111111111111111111111",
  });
  assert.equal(settlementWithEmptyKaspa.steps[1].done, true);

  const neither = computeGuidedOnboarding({
    ...baseInput,
    kaspaAddress: null,
    settlementAddress: null,
  });
  assert.equal(neither.steps[1].done, false);

  const blank = computeGuidedOnboarding({
    ...baseInput,
    kaspaAddress: "   ",
    settlementAddress: "  ",
  });
  assert.equal(blank.steps[1].done, false);

  const legacyFlag = computeGuidedOnboarding({ ...baseInput, payoutConfigured: true });
  assert.equal(legacyFlag.steps[1].done, true);

  assert.equal(isGuidedOnboardingPayoutSaved({ payoutConfigured: false, settlementAddress: "0xabc" }), true);
  assert.equal(isGuidedOnboardingPayoutSaved({ payoutConfigured: false }), false);
});

test("dashboard passes kaspa_address and payout_profile settlement_address into the checklist", () => {
  const client = webSrc("components/dashboard-client.tsx");
  assert.ok(client.includes("kaspaAddress={merchant.kaspa_address}"));
  assert.ok(client.includes("settlementAddress={merchant.payout_profile?.settlement_address}"));
  const checklist = webSrc("components/dashboard-onboarding-checklist.tsx");
  assert.ok(checklist.includes("kaspaAddress,"));
  assert.ok(checklist.includes("settlementAddress,"));
});
