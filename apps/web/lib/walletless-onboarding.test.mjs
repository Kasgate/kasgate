import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { ApiError, apiFetch } from "./api-client.ts";
import { checkChallenge, PAYOUT_LINK_PURPOSE, STEP_UP_PURPOSE } from "./challenge.ts";
import { deriveOnboardingChecklist } from "./dashboard-ux.ts";
import { isSameOriginMutation, isStrictCsrfPath } from "./server/csrf.ts";
import { extractErrorCode, extractErrorMessage } from "./server/gateway-errors.ts";
import {
  classifyPayout409Error,
  formatPayoutHeaderSummary,
  isMerchantPayoutConfigured,
  requiresStepUpForPayoutChange,
  SETTLEMENT_ASSET_OPTIONS,
} from "./walletless.ts";
import {
  describeWebAuthnError,
  formatWebAuthnError,
  shouldOfferEmailSignupFromPasskeyError,
} from "./webauthn.ts";

const WEB_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

test("CSRF hardening: rejects mutating requests to /api/auth/*, /api/merchants*, /api/payout* without Origin or Referer", () => {
  assert.equal(isStrictCsrfPath("/api/auth/email/request"), true);
  assert.equal(isStrictCsrfPath("/api/auth/passkey/login/verify"), true);
  assert.equal(isStrictCsrfPath("/api/merchants/me/payout"), true);
  assert.equal(isStrictCsrfPath("/api/merchant/rotate-key"), true);
  assert.equal(isStrictCsrfPath("/api/payout/test"), true);
  assert.equal(isStrictCsrfPath("/api/health"), false);

  const missingHeaders = new Request("https://kasgate.app/api/auth/email/request", { method: "POST" });
  assert.equal(isSameOriginMutation(missingHeaders, { siteUrl: "https://kasgate.app" }), false);

  const missingPayoutHeaders = new Request("https://kasgate.app/api/merchants/me/payout", { method: "PUT" });
  assert.equal(isSameOriginMutation(missingPayoutHeaders, { siteUrl: "https://kasgate.app" }), false);

  const crossOrigin = new Request("https://kasgate.app/api/auth/email/verify", {
    method: "POST",
    headers: { origin: "https://evil.example", host: "kasgate.app" },
  });
  assert.equal(isSameOriginMutation(crossOrigin, { siteUrl: "https://kasgate.app" }), false);

  const sameOrigin = new Request("https://kasgate.app/api/auth/email/verify", {
    method: "POST",
    headers: { origin: "https://kasgate.app", host: "kasgate.app" },
  });
  assert.equal(isSameOriginMutation(sameOrigin, { siteUrl: "https://kasgate.app" }), true);

  const sameRefererBehindProxy = new Request("http://127.0.0.1:3000/api/merchants/me/payout", {
    method: "PUT",
    headers: { referer: "https://kasgate.app/dashboard#dash-payout", "x-forwarded-host": "kasgate.app" },
  });
  assert.equal(isSameOriginMutation(sameRefererBehindProxy, { siteUrl: "https://kasgate.app" }), true);

  const safeGet = new Request("https://kasgate.app/api/merchants/me/payout", { method: "GET" });
  assert.equal(isSameOriginMutation(safeGet, { siteUrl: "https://kasgate.app" }), true);
});

test("Challenge verifier supports payout_link and step_up purposes", () => {
  const addr = "kaspatest:qz0s2a8a5e0m0x8w2y9u4r3t6p7n8m9k0j1h2g3f4d5s6a7q8w9e0r1t2y3u4";
  const expires = new Date(Date.now() + 300_000).toISOString();

  const payoutChallenge = [
    "KasGate",
    "Domain: api.testnet.kasgate.app",
    `Purpose: ${PAYOUT_LINK_PURPOSE}`,
    `Address: ${addr}`,
    "Nonce: 0123456789abcdef0123456789abcdef",
    `Expires: ${expires}`,
  ].join("\n");
  assert.equal(
    checkChallenge(payoutChallenge, {
      purpose: "payout_link",
      address: addr,
      domain: "api.testnet.kasgate.app",
      expiresAt: expires,
    }),
    null,
  );

  const stepUpChallenge = [
    "KasGate",
    "Domain: api.testnet.kasgate.app",
    `Purpose: ${STEP_UP_PURPOSE}`,
    `Address: ${addr}`,
    "Nonce: fedcba9876543210fedcba9876543210",
    `Expires: ${expires}`,
  ].join("\n");
  assert.equal(
    checkChallenge(stepUpChallenge, {
      purpose: "step_up",
      address: addr,
      domain: "api.testnet.kasgate.app",
      expiresAt: expires,
    }),
    null,
  );
  assert.notEqual(
    checkChallenge(stepUpChallenge, {
      purpose: "login",
      address: addr,
      domain: "api.testnet.kasgate.app",
      expiresAt: expires,
    }),
    null,
  );
});

test("Step-up rule: payout_configured === true requires step-up for ALL payout mutations; false does not", () => {
  // 1. Unconfigured walletless merchant saving initial stablecoin payout -> NO step-up
  assert.equal(
    requiresStepUpForPayoutChange({
      payoutConfigured: false,
      currentKaspaAddress: null,
      currentProfile: { payout_mode: "kas", settlement_asset: null, settlement_address: null, updated_at: null },
      nextMode: "stablecoin",
      nextSettlementAsset: "usdc:base",
      nextSettlementAddress: "0x1111111111111111111111111111111111111111",
    }),
    false,
  );

  // 2. Unconfigured walletless merchant saving initial KAS payout -> NO step-up
  assert.equal(
    requiresStepUpForPayoutChange({
      payoutConfigured: false,
      currentKaspaAddress: null,
      currentProfile: null,
      nextMode: "kas",
      nextKaspaAddress: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
    }),
    false,
  );

  // 3. Stablecoin-first merchant adding a Kaspa wallet (second rail) -> REQUIRES step-up
  assert.equal(
    requiresStepUpForPayoutChange({
      payoutConfigured: true,
      currentKaspaAddress: null,
      currentProfile: {
        payout_mode: "stablecoin",
        settlement_asset: "usdc:base",
        settlement_address: "0x1111111111111111111111111111111111111111",
        updated_at: null,
      },
      nextMode: "kas",
      nextKaspaAddress: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
    }),
    true,
  );

  // 4. KAS-first merchant adding a stablecoin address (second rail) -> REQUIRES step-up
  assert.equal(
    requiresStepUpForPayoutChange({
      payoutConfigured: true,
      currentKaspaAddress: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
      currentProfile: { payout_mode: "kas", settlement_asset: null, settlement_address: null, updated_at: null },
      nextMode: "stablecoin",
      nextSettlementAsset: "usdt:solana",
      nextSettlementAddress: "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU",
    }),
    true,
  );

  // 5. Dual-configured merchant switching payout_mode -> REQUIRES step-up
  assert.equal(
    requiresStepUpForPayoutChange({
      payoutConfigured: true,
      currentKaspaAddress: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
      currentProfile: {
        payout_mode: "stablecoin",
        settlement_asset: "usdc:base",
        settlement_address: "0x1111111111111111111111111111111111111111",
        updated_at: null,
      },
      nextMode: "kas",
    }),
    true,
  );
});

test("Onboarding Step 1 & header summary handle null kaspa_address and stablecoin-first merchants", () => {
  const unconfigured = {
    kaspa_address: null,
    payout_configured: false,
    payout_profile: { payout_mode: "kas", settlement_asset: null, settlement_address: null, updated_at: null },
  };
  assert.equal(isMerchantPayoutConfigured(unconfigured), false);
  assert.equal(formatPayoutHeaderSummary(unconfigured), null);

  const checklistUnconfigured = deriveOnboardingChecklist({
    kaspaAddress: null,
    payoutConfigured: false,
    payLinks: [],
    posPins: [],
    confirmedPaymentCount: 0,
  });
  assert.equal(checklistUnconfigured.steps[0].done, false);

  const stablecoinOnly = {
    kaspa_address: null,
    payout_configured: true,
    payout_profile: {
      payout_mode: "stablecoin",
      settlement_asset: "usdc:base",
      settlement_address: "0x1111111111111111111111111111111111111111",
      updated_at: null,
    },
  };
  assert.equal(isMerchantPayoutConfigured(stablecoinOnly), true);
  assert.match(formatPayoutHeaderSummary(stablecoinOnly) ?? "", /^USDC on Base -> 0x1111/);

  const checklistStablecoin = deriveOnboardingChecklist({
    kaspaAddress: null,
    payoutConfigured: true,
    payLinks: [],
    posPins: [],
    confirmedPaymentCount: 0,
  });
  assert.equal(checklistStablecoin.steps[0].done, true);
});

test("Gateway error extractor & 409 classifier handle FastAPI detail objects for payout_not_configured and kaspa_payout_required", () => {
  const body = JSON.stringify({
    detail: {
      error: "kaspa_payout_required",
      message: "a Kaspa payout address is required to create GateKeeper 402 endpoints",
    },
  });
  assert.equal(extractErrorCode(body), "kaspa_payout_required");
  assert.equal(extractErrorMessage(body, 409), "a Kaspa payout address is required to create GateKeeper 402 endpoints");

  const apiErr = new ApiError("payout required", 409, "payout_not_configured");
  assert.equal(classifyPayout409Error(apiErr)?.kind, "payout_not_configured");

  const plainErr = Object.assign(new Error("kaspa required"), { status: 409, code: "kaspa_payout_required" });
  assert.equal(classifyPayout409Error(plainErr)?.kind, "kaspa_payout_required");

  assert.deepEqual(
    SETTLEMENT_ASSET_OPTIONS.map((o) => o.slug),
    ["usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"],
  );
});

test("Public UI copy in new walletless files contains zero em/en dashes and zero partner names", () => {
  const filesToCheck = [
    "app/login/page.tsx",
    "components/login-form.tsx",
    "components/onboarding-wizard.tsx",
    "components/payout-setup-panel.tsx",
    "components/step-up-modal.tsx",
    "components/passkeys-panel.tsx",
    "components/payout-required-banner.tsx",
    "lib/walletless.ts",
  ];
  const forbidden = [/[–—]/, /ChangeNOW/i, /Changelly/i, /Guardarian/i];
  for (const rel of filesToCheck) {
    const src = readFileSync(path.join(WEB_ROOT, rel), "utf8");
    for (const pattern of forbidden) {
      assert.equal(pattern.test(src), false, `Forbidden pattern ${pattern} found in ${rel}`);
    }
  }
});

test("POS charge surfaces payout 409 banner when payout409 is set without chargeError, and clears it on a new charge", () => {
  const src = readFileSync(path.join(WEB_ROOT, "components/pos-counter.tsx"), "utf8");
  // Both the charge (QR) view and the keypad view render the banner block on chargeError || payout409.
  const guards = src.match(/\{chargeError \|\| payout409 \? \(/g) ?? [];
  assert.equal(guards.length, 2);
  assert.equal(/\{chargeError \? \(\s*<div[^>]*>\s*<PayoutRequiredBanner/.test(src), false);
  const keypad = src.slice(src.indexOf('data-testid="pos-keypad-screen"'));
  assert.ok(keypad.includes("{chargeError || payout409 ? ("));
  assert.ok(keypad.includes("<PayoutRequiredBanner info={payout409} />"));
  assert.ok(keypad.includes("{chargeError ? <ErrorBanner message={chargeError} /> : null}"));
  // Starting a new charge clears any previous payout 409 banner.
  const handleCharge = src.slice(src.indexOf("const handleCharge = useCallback"), src.indexOf("const handleCharge = useCallback") + 200);
  assert.ok(handleCharge.includes("setChargeError(null);"));
  assert.ok(handleCharge.includes("setPayout409(null);"));
});

test("CSRF allowlist ignores spoofed X-Forwarded-Host and trusts Host, request URL, and NEXT_PUBLIC_SITE_URL only", () => {
  const spoofed = new Request("http://127.0.0.1:3000/api/auth/email/verify", {
    method: "POST",
    headers: { origin: "https://evil.example", host: "kasgate.app", "x-forwarded-host": "evil.example" },
  });
  assert.equal(isSameOriginMutation(spoofed, { siteUrl: "https://kasgate.app" }), false);
  assert.equal(isSameOriginMutation(spoofed), false);

  const spoofedReferer = new Request("https://kasgate.app/api/merchants/me/payout", {
    method: "PUT",
    headers: { referer: "https://evil.example/attack", host: "kasgate.app", "x-forwarded-host": "evil.example" },
  });
  assert.equal(isSameOriginMutation(spoofedReferer, { siteUrl: "https://kasgate.app" }), false);

  const spoofedNoSiteUrl = new Request("http://internal:3000/api/payout/test", {
    method: "POST",
    headers: { origin: "https://evil.example", "x-forwarded-host": "evil.example" },
  });
  assert.equal(isSameOriginMutation(spoofedNoSiteUrl), false);

  // Legitimate same-origin requests still pass via Host, request URL, or configured site URL.
  const byHost = new Request("http://127.0.0.1:3000/api/auth/email/verify", {
    method: "POST",
    headers: { origin: "https://kasgate.app", host: "kasgate.app" },
  });
  assert.equal(isSameOriginMutation(byHost), true);
  const byUrl = new Request("https://kasgate.app/api/auth/email/verify", {
    method: "POST",
    headers: { origin: "https://kasgate.app" },
  });
  assert.equal(isSameOriginMutation(byUrl), true);
  const bySiteUrl = new Request("http://127.0.0.1:3000/api/merchants/me/payout", {
    method: "PUT",
    headers: { referer: "https://kasgate.app/dashboard", host: "127.0.0.1:3000", "x-forwarded-host": "evil.example" },
  });
  assert.equal(isSameOriginMutation(bySiteUrl, { siteUrl: "https://kasgate.app" }), true);

  const csrfSrc = readFileSync(path.join(WEB_ROOT, "lib/server/csrf.ts"), "utf8");
  assert.equal(csrfSrc.includes('request.headers.get("x-forwarded-host")'), false);
});

test("HTTP 503 email_delivery_unavailable keeps the gateway message while generic 503 still maps to node unavailable", async () => {
  const { fromGatewayFailure } = await import("./server/route.ts");
  const { KASPA_UNAVAILABLE_MESSAGE } = await import("./errors.ts");

  const gatewayBody = JSON.stringify({
    error: "email_delivery_unavailable",
    detail: "email delivery is currently unavailable",
    message: "email delivery is currently unavailable",
  });
  assert.equal(extractErrorCode(gatewayBody), "email_delivery_unavailable");
  assert.equal(extractErrorCode(JSON.stringify({ code: "email_delivery_unavailable" })), "email_delivery_unavailable");
  assert.equal(extractErrorCode(JSON.stringify({ detail: { code: "email_delivery_unavailable" } })), "email_delivery_unavailable");

  const emailDown = fromGatewayFailure({
    ok: false,
    status: 503,
    message: extractErrorMessage(gatewayBody, 503),
    code: extractErrorCode(gatewayBody),
  });
  assert.equal(emailDown.status, 503);
  const emailDownBody = (await emailDown.json());
  assert.equal(emailDownBody.error, "email delivery is currently unavailable");
  assert.equal(emailDownBody.code, "email_delivery_unavailable");

  const generic = fromGatewayFailure({ ok: false, status: 503, message: "upstream exploded" });
  assert.equal(generic.status, 503);
  const genericBody = (await generic.json());
  assert.equal(genericBody.error, KASPA_UNAVAILABLE_MESSAGE);
  assert.equal(genericBody.code, "rpc_unavailable");

  const originalFetch = globalThis.fetch;
  const respond = (status, body) => {
    globalThis.fetch = (async () =>
      new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
  };
  try {
    // BFF body shape: { error: message, code }
    respond(503, { error: "email delivery is currently unavailable", code: "email_delivery_unavailable" });
    await assert.rejects(apiFetch("/api/auth/email/request", { method: "POST", body: {} }), (err) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.status, 503);
      assert.equal(err.code, "email_delivery_unavailable");
      assert.equal(err.message, "email delivery is currently unavailable");
      return true;
    });
    // Raw gateway body shape: top-level {error: code, detail, message}
    respond(503, {
      error: "email_delivery_unavailable",
      detail: "email delivery is currently unavailable",
      message: "email delivery is currently unavailable",
    });
    await assert.rejects(apiFetch("/api/auth/email/request", { method: "POST", body: {} }), (err) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.code, "email_delivery_unavailable");
      assert.equal(err.message, "email delivery is currently unavailable");
      return true;
    });
    // Nested FastAPI detail.code shape
    respond(503, { detail: { code: "email_delivery_unavailable", message: "email delivery is currently unavailable" } });
    await assert.rejects(apiFetch("/api/auth/step-up/email/request", { method: "POST", body: {} }), (err) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.code, "email_delivery_unavailable");
      return true;
    });
    // Generic 503 still falls back to the Kaspa node unavailable message.
    respond(503, { error: "something else" });
    await assert.rejects(apiFetch("/api/anything"), (err) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.code, "rpc_unavailable");
      assert.equal(err.message, KASPA_UNAVAILABLE_MESSAGE);
      return true;
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("Dashboard exposes a single unique #dash-security anchor and login tabs stay on one line", () => {
  const passkeys = readFileSync(path.join(WEB_ROOT, "components/passkeys-panel.tsx"), "utf8");
  const dashboard = readFileSync(path.join(WEB_ROOT, "components/dashboard-client.tsx"), "utf8");
  assert.equal(passkeys.includes('id="dash-security"'), false);
  assert.equal((dashboard.match(/id="dash-security"/g) ?? []).length, 1);
  const login = readFileSync(path.join(WEB_ROOT, "components/login-form.tsx"), "utf8");
  const tabs = login.slice(login.indexOf('role="tablist"'), login.indexOf("{method === \"email\" ? <EmailLogin"));
  assert.equal((tabs.match(/whitespace-nowrap/g) ?? []).length, 6);
});

test("CSRF hardening: DELETE /api/session (sign out) is strict and rejects mutations without Origin or Referer", () => {
  assert.equal(isStrictCsrfPath("/api/session"), true);
  assert.equal(isStrictCsrfPath("/api/session/other"), false);
  const missing = new Request("https://kasgate.app/api/session", { method: "DELETE" });
  assert.equal(isSameOriginMutation(missing, { siteUrl: "https://kasgate.app" }), false);
  const cross = new Request("https://kasgate.app/api/session", {
    method: "DELETE",
    headers: { origin: "https://evil.example", host: "kasgate.app" },
  });
  assert.equal(isSameOriginMutation(cross, { siteUrl: "https://kasgate.app" }), false);
  const same = new Request("https://kasgate.app/api/session", {
    method: "DELETE",
    headers: { origin: "https://kasgate.app", host: "kasgate.app" },
  });
  assert.equal(isSameOriginMutation(same, { siteUrl: "https://kasgate.app" }), true);
  const routeSrc = readFileSync(path.join(WEB_ROOT, "app/api/session/route.ts"), "utf8");
  assert.equal(routeSrc.includes("checkSameOrigin(request)"), true);
});

const CHROME_RAW =
  "The operation either timed out or was not allowed. See: https://www.w3.org/TR/webauthn-2/#sctn-privacy-considerations-client.";
const LOGIN_COPY =
  "No Passkey found for KasGate on this device, or sign in was cancelled. New here? Sign up with the Email tab first, then add a Passkey in your dashboard.";
const PROMPT_COPY = "Passkey prompt was cancelled or timed out. Try again when ready.";

function domError(name, message = CHROME_RAW) {
  return new DOMException(message, name);
}

function assertCleanCopy(message) {
  assert.equal(/[\u2013\u2014]/.test(message), false, "dash found in: " + message);
  assert.equal(/w3\.org|https?:\/\//i.test(message), false, "raw URL found in: " + message);
}

test("WebAuthn mapper: NotAllowedError maps by context", () => {
  const err = domError("NotAllowedError");
  assert.equal(formatWebAuthnError(err, "login"), LOGIN_COPY);
  assert.equal(formatWebAuthnError(err, "register"), PROMPT_COPY);
  assert.equal(formatWebAuthnError(err, "step_up"), PROMPT_COPY);
  assert.equal(describeWebAuthnError(err, "login").showEmailSwitch, true);
  assert.equal(describeWebAuthnError(err, "register").showEmailSwitch, false);
  assert.equal(describeWebAuthnError(err, "step_up").showEmailSwitch, false);
  assert.equal(shouldOfferEmailSignupFromPasskeyError(err), true);
});

test("WebAuthn mapper: AbortError maps by context", () => {
  const err = domError("AbortError", "The operation was aborted.");
  assert.equal(formatWebAuthnError(err, "login"), LOGIN_COPY);
  assert.equal(formatWebAuthnError(err, "register"), PROMPT_COPY);
  assert.equal(formatWebAuthnError(err, "step_up"), PROMPT_COPY);
  assert.equal(shouldOfferEmailSignupFromPasskeyError(err), true);
});

test("WebAuthn mapper: raw Chrome WebAuthn string without a DOMException name is mapped", () => {
  for (const err of [new Error(CHROME_RAW), CHROME_RAW, { message: CHROME_RAW }]) {
    assert.equal(formatWebAuthnError(err, "login"), LOGIN_COPY);
    assert.equal(formatWebAuthnError(err, "register"), PROMPT_COPY);
    assert.equal(formatWebAuthnError(err, "step_up"), PROMPT_COPY);
  }
  const other = new Error("Passkey sign-in was cancelled.");
  assert.equal(formatWebAuthnError(other, "register"), "Passkey sign-in was cancelled.");
  const otherW3c = new Error("Something failed. See: https://www.w3.org/TR/webauthn-3/");
  assert.equal(formatWebAuthnError(otherW3c, "step_up"), PROMPT_COPY);
});

test("WebAuthn mapper: InvalidStateError, SecurityError, NotSupportedError", () => {
  assert.equal(
    formatWebAuthnError(domError("InvalidStateError", "The authenticator was previously registered"), "register"),
    "A Passkey for this device is already registered on your account.",
  );
  for (const context of ["login", "step_up"]) {
    const msg = formatWebAuthnError(domError("InvalidStateError", "invalid state"), context);
    assert.equal(msg, "This Passkey cannot be used right now. Try again, or use the Email tab instead.");
  }
  for (const context of ["login", "register", "step_up"]) {
    assert.equal(
      formatWebAuthnError(domError("SecurityError", "The operation is insecure."), context),
      "Passkeys require a secure HTTPS connection on this site.",
    );
    assert.equal(
      formatWebAuthnError(domError("NotSupportedError", "Unsupported."), context),
      "This browser or device does not support Passkeys. Use the Email tab instead.",
    );
  }
});

test("WebAuthn mapper: normal server and API errors pass through unchanged", () => {
  const api = new ApiError("Invalid or expired code", 400, "invalid_code");
  for (const context of ["login", "register", "step_up"]) {
    assert.equal(formatWebAuthnError(api, context), "Invalid or expired code");
    assert.equal(formatWebAuthnError(new Error("Passkey sign-in was cancelled."), context), "Passkey sign-in was cancelled.");
    assert.equal(describeWebAuthnError(api, context).showEmailSwitch, false);
  }
  assert.equal(shouldOfferEmailSignupFromPasskeyError(api), false);
  assert.equal(formatWebAuthnError(undefined, "login"), "Something went wrong. Please try again.");
});

test("WebAuthn mapper copy never contains dashes or raw URLs, and every call site uses the mapper", () => {
  for (const context of ["login", "register", "step_up"]) {
    for (const name of ["NotAllowedError", "AbortError", "InvalidStateError", "SecurityError", "NotSupportedError"]) {
      assertCleanCopy(formatWebAuthnError(domError(name), context));
    }
    assertCleanCopy(formatWebAuthnError(new Error(CHROME_RAW), context));
  }
  for (const file of [
    "components/login-form.tsx",
    "components/passkeys-panel.tsx",
    "components/step-up-modal.tsx",
    "components/onboarding-wizard.tsx",
  ]) {
    const src = readFileSync(path.join(WEB_ROOT, file), "utf8");
    if (!src.includes("navigator.credentials.")) continue;
    assert.ok(/describeWebAuthnError|formatWebAuthnError/.test(src), file + " should use the WebAuthn error mapper");
  }
  const login = readFileSync(path.join(WEB_ROOT, "components/login-form.tsx"), "utf8");
  assert.ok(login.includes("Switch to Email sign up"));
  assert.ok(
    login.includes(
      "First time here? Create your account with Email first, then add a Passkey in one tap inside Security &amp; Passkeys.",
    ),
  );
});
