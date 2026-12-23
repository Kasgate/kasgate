import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { ApiError } from "./api-client.ts";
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

const WEB_ROOT = path.resolve(import.meta.dirname, "..");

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
