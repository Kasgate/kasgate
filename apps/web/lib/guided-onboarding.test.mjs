import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import {
  GUIDED_ONBOARDING_ACTIONS,
  GUIDED_SETUP_SUPPORT_EMAIL,
  WOOCOMMERCE_PAIRING_PLUGIN_URL,
  buildApprovalPayload,
  canMutateWizard,
  canPromoteToMainnet,
  extractRollbackSummary,
  formatDiffValue,
  formatPairingCountdown,
  isHaltedForHumanHandoff,
  isValidOnboardingAction,
  isValidOnboardingSessionId,
  mergeSessionUpdate,
  normalizeOnboardingConfig,
  resolveCurrentStep,
} from "./guided-onboarding.ts";

const root = process.cwd();

test("isValidOnboardingSessionId accepts safe ids and rejects traversal or unsafe chars", () => {
  assert.equal(isValidOnboardingSessionId("sess_1234567890abcdef"), true);
  assert.equal(isValidOnboardingSessionId("550e8400-e29b-41d4-a716-446655440000"), true);
  assert.equal(isValidOnboardingSessionId(""), false);
  assert.equal(isValidOnboardingSessionId("../etc/passwd"), false);
  assert.equal(isValidOnboardingSessionId("foo/bar"), false);
  assert.equal(isValidOnboardingSessionId("foo..bar"), false);
  assert.equal(isValidOnboardingSessionId("has space"), false);
  assert.equal(isValidOnboardingSessionId("a".repeat(129)), false);
});

test("isValidOnboardingAction accepts only locked onboarding actions", () => {
  for (const action of GUIDED_ONBOARDING_ACTIONS) {
    assert.equal(isValidOnboardingAction(action), true);
  }
  assert.equal(isValidOnboardingAction("delete"), false);
  assert.equal(isValidOnboardingAction("../recon"), false);
});

test("normalizeOnboardingConfig fails closed unless enabled === true", () => {
  assert.deepEqual(normalizeOnboardingConfig(null), { enabled: false });
  assert.deepEqual(normalizeOnboardingConfig(undefined), { enabled: false });
  assert.deepEqual(normalizeOnboardingConfig({}), { enabled: false });
  assert.deepEqual(normalizeOnboardingConfig({ enabled: "true" }), { enabled: false });
  assert.deepEqual(normalizeOnboardingConfig({ enabled: false }), { enabled: false });
  assert.deepEqual(normalizeOnboardingConfig({ enabled: true }), { enabled: true });
  assert.deepEqual(normalizeOnboardingConfig({ enabled: true, platforms: ["shopify", "woocommerce"] }), {
    enabled: true,
    platforms: ["shopify", "woocommerce"],
  });
});

test("resolveCurrentStep handles numeric steps, string keys, and state fallbacks", () => {
  assert.equal(resolveCurrentStep({ current_step: 1, state: "created" }), 1);
  assert.equal(resolveCurrentStep({ current_step: 4, state: "staged_testnet" }), 4);
  assert.equal(resolveCurrentStep({ current_step: "2", state: "created" }), 2);
  assert.equal(resolveCurrentStep({ current_step: "verify_ownership", state: "created" }), 2);
  assert.equal(resolveCurrentStep({ current_step: "stage_testnet", state: "created" }), 3);
  assert.equal(resolveCurrentStep({ current_step: "verify-testnet", state: "created" }), 4);
  assert.equal(resolveCurrentStep({ current_step: "promote", state: "created" }), 5);
  assert.equal(resolveCurrentStep({ current_step: "unknown", state: "awaiting_plugin_install" }), 2);
  assert.equal(resolveCurrentStep({ current_step: "unknown", state: "ownership_verified" }), 3);
  assert.equal(resolveCurrentStep({ current_step: "unknown", state: "testnet_verified" }), 5);
});

test("halted_human_handoff locks mutating actions and Mainnet promotion requires testnet_tx_id", () => {
  const activeNoTx = { state: "staged_testnet", testnet_tx_id: null };
  assert.equal(isHaltedForHumanHandoff(activeNoTx), false);
  assert.equal(canMutateWizard(activeNoTx), true);
  assert.equal(canPromoteToMainnet(activeNoTx), false);

  const activeWithTx = { state: "testnet_verified", testnet_tx_id: "tx_tn10_abc123" };
  assert.equal(canPromoteToMainnet(activeWithTx), true);

  const halted = { state: "halted_human_handoff", testnet_tx_id: "tx_tn10_abc123" };
  assert.equal(isHaltedForHumanHandoff(halted), true);
  assert.equal(canMutateWizard(halted), false);
  assert.equal(canPromoteToMainnet(halted), false);
});

test("buildApprovalPayload requires non-empty step_key and approval_token", () => {
  assert.equal(buildApprovalPayload(null), null);
  assert.equal(
    buildApprovalPayload({
      step_key: "",
      approval_token: "tok_123",
      payload_hash: "abc",
      expires_at: "2026-12-27T12:00:00Z",
      diff_before: {},
      diff_after: {},
    }),
    null,
  );
  assert.deepEqual(
    buildApprovalPayload({
      step_key: "stage_testnet",
      approval_token: "tok_123",
      payload_hash: "abc",
      expires_at: "2026-12-27T12:00:00Z",
      diff_before: { mode: "off" },
      diff_after: { mode: "testnet" },
    }),
    { step_key: "stage_testnet", approval_token: "tok_123" },
  );
});

test("extractRollbackSummary handles partial_rollback from both nested and top-level fields", () => {
  const summary = extractRollbackSummary(
    {
      state: "partial_rollback",
      reverted: [{ target: "webhook", summary: "Removed Testnet webhook" }],
      failed: [{ target: "checkout_script", error: "Permission denied", error_code: "forbidden" }],
      manual_cleanup_steps: [
        { target: "WordPress plugin", instruction: "Disable KasGate Pay under WooCommerce Payments." },
      ],
    },
    null,
  );
  assert.equal(summary.visible, true);
  assert.equal(summary.isPartial, true);
  assert.equal(summary.reverted.length, 1);
  assert.equal(summary.failed.length, 1);
  assert.equal(summary.manualCleanupSteps.length, 1);
  assert.equal(summary.manualCleanupSteps[0].target, "WordPress plugin");
});

test("formatDiffValue and formatPairingCountdown format cleanly", () => {
  assert.equal(formatDiffValue(null), "None");
  assert.match(formatDiffValue({ enabled: true }), /"enabled": true/);
  assert.equal(formatPairingCountdown("2026-12-27T12:15:00Z", Date.parse("2026-12-27T12:00:00Z")), "15m 00s remaining");
  assert.equal(formatPairingCountdown("2026-12-27T11:59:00Z", Date.parse("2026-12-27T12:00:00Z")), "Expired");
});

test("mergeSessionUpdate preserves action_log when incoming update omits it", () => {
  const base = mergeSessionUpdate(null, {
    id: "sess_1",
    state: "created",
    action_log: [
      {
        seq: 1,
        ts: "2026-12-27T12:00:00Z",
        actor: "merchant",
        action_type: "session_created",
        target: "session",
        status: "ok",
        error_code: null,
        summary: "Created session",
      },
    ],
  });
  const next = mergeSessionUpdate(base, { state: "recon_complete" });
  assert.equal(next?.state, "recon_complete");
  assert.equal(next?.action_log.length, 1);
});

test("BFF routes enforce force-dynamic, CSRF, session auth, fail-closed config, and SSE headers", () => {
  const routeFiles = [
    "app/api/onboarding/config/route.ts",
    "app/api/onboarding/sessions/route.ts",
    "app/api/onboarding/sessions/[id]/route.ts",
    "app/api/onboarding/sessions/[id]/events/route.ts",
    "app/api/onboarding/sessions/[id]/recon/route.ts",
    "app/api/onboarding/sessions/[id]/verify-ownership/route.ts",
    "app/api/onboarding/sessions/[id]/apply/route.ts",
    "app/api/onboarding/sessions/[id]/verify-testnet/route.ts",
    "app/api/onboarding/sessions/[id]/promote/route.ts",
    "app/api/onboarding/sessions/[id]/rollback/route.ts",
    "app/api/onboarding/sessions/[id]/handoff/route.ts",
  ];
  for (const rel of routeFiles) {
    const src = readFileSync(join(root, rel), "utf8");
    assert.match(src, /export const dynamic = "force-dynamic"/, `${rel} must set force-dynamic`);
  }

  const proxySrc = readFileSync(join(root, "lib/server/guided-onboarding-proxy.ts"), "utf8");
  assert.match(proxySrc, /requireStrictSameOrigin/);
  assert.match(proxySrc, /requireSession/);
  assert.match(proxySrc, /isValidOnboardingSessionId/);
  assert.match(proxySrc, /text\/event-stream/);
  assert.match(proxySrc, /no-cache, no-transform/);
  assert.match(proxySrc, /X-Accel-Buffering/);
  assert.match(proxySrc, /request\.signal\.addEventListener\("abort"/);
  assert.match(proxySrc, /enabled:\s*false/);
});

test("new Guided Store Setup UI files obey strict dash-free, no-Beta, and no-forbidden-copy rules", () => {
  const publicUiFiles = [
    "components/guided-store-setup-cta.tsx",
    "components/guided-store-setup-start.tsx",
    "components/guided-store-setup-wizard.tsx",
    "app/onboarding/assistant/page.tsx",
    "app/onboarding/assistant/[session_id]/page.tsx",
  ];

  // Forbidden strings in public UI files (code, comments, and copy)
  const forbidden = /\b(beta|v2|gatekeeper|chief of staff|changenow|changelly)\b|SUE-\d+|KA-\d+|—|–|\/workspace\//i;

  for (const rel of publicUiFiles) {
    const src = readFileSync(join(root, rel), "utf8");
    assert.equal(forbidden.test(src), false, `Forbidden term or em/en dash found in ${rel}`);

    // Extract JSX text nodes between > and < and ensure no prose hyphens like "one-tap" or "non-custodial"
    const noCode = src.replace(/<code[\s\S]*?<\/code>/g, "<code></code>");
    const jsxTextMatches = [...noCode.matchAll(/<[A-Za-z][^>]*>([^<>{}]+)<\/[A-Za-z]/g)].map((m) => m[1].trim()).filter(Boolean);
    for (const text of jsxTextMatches) {
      assert.equal(
        /[A-Za-z0-9]-[A-Za-z]/.test(text),
        false,
        `Prose hyphen found in ${rel}: "${text}"`,
      );
      assert.equal(
        /\b(ai|assistant|bot|agent)\b/i.test(text),
        false,
        `Internal or disallowed term found in visible copy in ${rel}: "${text}"`,
      );
    }
  }

  const ctaSrc = readFileSync(join(root, "components/guided-store-setup-cta.tsx"), "utf8");
  assert.match(ctaSrc, /Guided Store Setup/);
  assert.match(ctaSrc, /Optional helper/);

  const wizardSrc = readFileSync(join(root, "components/guided-store-setup-wizard.tsx"), "utf8");
  assert.match(wizardSrc, /Roll Back All/);
  assert.match(wizardSrc, /Request Human Setup Help/);
  assert.match(wizardSrc, /Approve & Apply/);
  assert.equal(WOOCOMMERCE_PAIRING_PLUGIN_URL, "https://kasgate.app/downloads/woocommerce-kasgate-pay.zip");
  assert.equal(GUIDED_SETUP_SUPPORT_EMAIL, "support@kasgate.app");
});
