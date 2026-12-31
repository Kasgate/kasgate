import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import {
  GUIDED_ONBOARDING_ACTIONS,
  GUIDED_SETUP_SUPPORT_EMAIL,
  WOOCOMMERCE_PAIRING_PLUGIN_URL,
  appendActionLogEntry,
  buildApprovalSubmission,
  buildShopifyOAuthVerifyPayload,
  canMutateWizard,
  canPromoteToMainnet,
  extractRollbackSummary,
  formatDiffValue,
  formatPairingCountdown,
  isHaltedForHumanHandoff,
  isSessionCompleted,
  isValidOnboardingAction,
  isValidOnboardingSessionId,
  mergeSessionUpdate,
  normalizeOnboardingConfig,
  parsePendingApproval,
  resolveCurrentStep,
  shouldReconnectAfterStreamEnd,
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

test("resolveCurrentStep handles numeric steps, string keys, and completed terminal state", () => {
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
  assert.equal(resolveCurrentStep({ current_step: "unknown", state: "completed" }), 5);
  assert.equal(isSessionCompleted({ state: "completed" }), true);
  assert.equal(isSessionCompleted({ state: "testnet_verified" }), false);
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

test("parsePendingApproval and buildApprovalSubmission preserve target_action, request_body, and payload_sha256", () => {
  assert.equal(parsePendingApproval(null), null);
  assert.equal(parsePendingApproval({ step_key: "stage_testnet", approval_token: "", target_action: "apply" }), null);

  const applyApproval = parsePendingApproval({
    approval_required: true,
    approval_token: "tok_apply_123",
    step_key: "stage_testnet",
    target_action: "apply",
    payload_sha256: "e3b0c44298fc1c149afbf4c8996fb924",
    expires_at: "2026-12-27T12:15:00Z",
    diff_before: { enabled: false },
    diff_after: { enabled: true, network: "testnet-10" },
    action_preview: "Enable KasGate Pay on Testnet 10",
    request_body: { config_version: 1 },
  });
  assert.ok(applyApproval);
  assert.equal(applyApproval.target_action, "apply");
  assert.equal(applyApproval.payload_sha256, "e3b0c44298fc1c149afbf4c8996fb924");
  assert.deepEqual(buildApprovalSubmission(applyApproval), {
    targetAction: "apply",
    body: { config_version: 1, approval_token: "tok_apply_123" },
  });

  const promoteApproval = parsePendingApproval({
    approval_required: true,
    approval_token: "tok_promote_456",
    step_key: "promote_mainnet",
    target_action: "promote",
    payload_sha256: "9f86d081884c7d659a2feaa0c55ad015",
    expires_at: "2026-12-27T12:15:00Z",
    diff_before: { network: "testnet-10" },
    diff_after: { network: "mainnet" },
    request_body: { confirm_mainnet: true },
  });
  assert.ok(promoteApproval);
  assert.deepEqual(buildApprovalSubmission(promoteApproval), {
    targetAction: "promote",
    body: { confirm_mainnet: true, approval_token: "tok_promote_456" },
  });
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

test("formatDiffValue, formatPairingCountdown, and appendActionLogEntry work cleanly", () => {
  assert.equal(formatDiffValue(null), "None");
  assert.match(formatDiffValue({ enabled: true }), /"enabled": true/);
  assert.equal(formatPairingCountdown("2026-12-27T12:15:00Z", Date.parse("2026-12-27T12:00:00Z")), "15m 00s remaining");
  assert.equal(formatPairingCountdown("2026-12-27T11:59:00Z", Date.parse("2026-12-27T12:00:00Z")), "Expired");

  const entry1 = {
    seq: 1,
    ts: "2026-12-27T12:00:00Z",
    actor: "merchant",
    action_type: "session_created",
    target: "session",
    status: "ok",
    error_code: null,
    summary: "Created session",
  };
  const entry2 = { ...entry1, seq: 2, action_type: "recon_complete", summary: "Recon complete" };
  const after1 = appendActionLogEntry([entry1], entry1);
  assert.equal(after1.length, 1);
  const after2 = appendActionLogEntry(after1, entry2);
  assert.equal(after2.length, 2);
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

test("BFF routes enforce force-dynamic, CSRF, session auth, fail-closed gating, 428 passthrough, and SSE headers", () => {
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
    assert.match(src, /export const dynamic = "force-dynamic"/, rel + " must set force-dynamic");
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
  assert.equal((proxySrc.match(/isGuidedOnboardingEnabled\(\)/g) ?? []).length >= 4, true, "All 4 BFF proxies must gate on isGuidedOnboardingEnabled()");
  assert.match(proxySrc, /onboarding_disabled/);
  assert.match(proxySrc, /upstream\.status === 428/);
  assert.match(proxySrc, /status:\s*428/);

  const sessionPageSrc = readFileSync(join(root, "app/onboarding/assistant/[session_id]/page.tsx"), "utf8");
  assert.match(sessionPageSrc, /isGuidedOnboardingEnabled/);
  assert.match(sessionPageSrc, /guided-store-setup-disabled/);
});

test("wire contract invariants: pay_link/partner_bridge, pairing_code, tx_id, completed, named SSE listeners, and break-all", () => {
  const libSrc = readFileSync(join(root, "lib/guided-onboarding.ts"), "utf8");
  const startSrc = readFileSync(join(root, "components/guided-store-setup-start.tsx"), "utf8");
  const wizardSrc = readFileSync(join(root, "components/guided-store-setup-wizard.tsx"), "utf8");
  const ctaSrc = readFileSync(join(root, "components/guided-store-setup-cta.tsx"), "utf8");

  for (const src of [libSrc, startSrc, wizardSrc, ctaSrc]) {
    assert.equal(/\b(mode_a|mode_b|promoted_mainnet)\b/.test(src), false, "Legacy mode_a/mode_b/promoted_mainnet must not remain");
  }

  assert.match(ctaSrc, /\/onboarding\/assistant/);
  assert.match(startSrc, /shopify_mode/);
  assert.match(startSrc, /pay_link/);
  assert.match(startSrc, /partner_bridge/);
  assert.match(startSrc, /store_url:\s*trimmedUrl/);
  assert.match(wizardSrc, /runAction\("recon",\s*\{\}\)/);

  assert.match(wizardSrc, /response\.status === 428/);
  assert.match(wizardSrc, /buildApprovalSubmission/);
  assert.match(wizardSrc, /submission\.targetAction/);

  assert.match(wizardSrc, /pairing_code:\s*pairingCodeInput\.trim\(\)/);
  assert.match(wizardSrc, /buildShopifyOAuthVerifyPayload/);
  assert.match(wizardSrc, /shouldReconnectAfterStreamEnd/);
  const sessionPageSrc = readFileSync(join(root, "app/onboarding/assistant/[session_id]/page.tsx"), "utf8");
  for (const param of ["code", "state", "shop", "hmac", "timestamp", "host"]) {
    assert.match(sessionPageSrc, new RegExp("resolvedSearch\\." + param));
  }
  assert.match(wizardSrc, /runAction\("verify-ownership",\s*\{\}\)/);

  assert.match(wizardSrc, /tx_id:\s*txIdInput\.trim\(\)/);
  assert.match(wizardSrc, /isSessionCompleted/);

  assert.match(wizardSrc, /es\.addEventListener\("session"/);
  assert.match(wizardSrc, /es\.addEventListener\("action"/);
  assert.match(wizardSrc, /es\.addEventListener\("end"/);
  assert.match(wizardSrc, /es\.addEventListener\("error"/);

  assert.match(wizardSrc, /data-testid="session-store-url" className="break-all/);
});

test("new Guided Store Setup UI files obey strict dash-free, no-Beta, and no-forbidden-copy rules", () => {
  const publicUiFiles = [
    "components/guided-store-setup-cta.tsx",
    "components/guided-store-setup-start.tsx",
    "components/guided-store-setup-wizard.tsx",
    "app/onboarding/assistant/page.tsx",
    "app/onboarding/assistant/[session_id]/page.tsx",
  ];

  const forbidden = /\b(beta|v2|gatekeeper|chief of staff|changenow|changelly)\b|SUE-\d+|KA-\d+|—|–|\/workspace\//i;

  for (const rel of publicUiFiles) {
    const src = readFileSync(join(root, rel), "utf8");
    assert.equal(forbidden.test(src), false, "Forbidden term or em/en dash found in " + rel);

    const noCode = src.replace(/<code[\s\S]*?<\/code>/g, "<code></code>");
    const jsxTextMatches = [...noCode.matchAll(/<[A-Za-z][^>]*>([^<>{}]+)<\/[A-Za-z]/g)].map((m) => m[1].trim()).filter(Boolean);
    for (const text of jsxTextMatches) {
      assert.equal(
        /[A-Za-z0-9]-[A-Za-z]/.test(text),
        false,
        "Prose hyphen found in " + rel + ": " + text,
      );
      assert.equal(
        /\b(ai|assistant|bot|agent)\b/i.test(text),
        false,
        "Internal or disallowed term found in visible copy in " + rel + ": " + text,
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

test("buildShopifyOAuthVerifyPayload emits full OAuth HMAC verification payload", () => {
  assert.deepEqual(
    buildShopifyOAuthVerifyPayload({
      code: " shpoauth_123 ",
      state: " st_456 ",
      shop: " demo.myshopify.com ",
      hmac: " deadbeef ",
      timestamp: " 1735300000 ",
      host: " ZGVtby5teXNob3BpZnkuY29tL2FkbWlu ",
    }),
    {
      method: "oauth",
      code: "shpoauth_123",
      state: "st_456",
      shop: "demo.myshopify.com",
      hmac: "deadbeef",
      timestamp: "1735300000",
      host: "ZGVtby5teXNob3BpZnkuY29tL2FkbWlu",
    },
  );
  assert.deepEqual(
    buildShopifyOAuthVerifyPayload({ code: "abc", state: "xyz" }),
    { method: "oauth", code: "abc", state: "xyz" },
  );
});

test("shouldReconnectAfterStreamEnd reconnects on reconnect:true or non-terminal states and stops on terminal states", () => {
  assert.equal(shouldReconnectAfterStreamEnd({ state: "staged_testnet", reconnect: true }, "staged_testnet"), true);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "completed", reconnect: true }, "completed"), true);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "ownership_verified" }, "ownership_verified"), true);
  assert.equal(shouldReconnectAfterStreamEnd(null, "recon_complete"), true);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "completed", reconnect: false }, "completed"), false);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "completed" }, "completed"), false);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "rolled_back" }, "rolled_back"), false);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "partial_rollback" }, "partial_rollback"), false);
  assert.equal(shouldReconnectAfterStreamEnd({ state: "halted_human_handoff" }, "halted_human_handoff"), false);
});


// ---- Guided Store Setup docs pass and /pay Preview copy -----------------------------------------------------------

const docsSrc = (p) => readFileSync(join(root, p), "utf8");

function guidedSection(md) {
  const i = md.indexOf("## Guided Store Setup");
  return i < 0 ? "" : md.slice(i);
}

function assertCleanProse(text, label) {
  assert.doesNotMatch(text, /\bbeta\b|\bv2\b/i, label + " has no Beta or V2");
  assert.doesNotMatch(text, /[\u2014\u2013]/, label + " has no em or en dashes");
  const prose = text
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`[^`]*`/g, " ")
    .replace(/<code[\s\S]*?<\/code>/g, " ")
    .replace(/https?:\/\/\S+/g, " ");
  const hyphen = prose.match(/[A-Za-z0-9]+-[A-Za-z0-9]+/);
  assert.equal(hyphen, null, label + " has a prose hyphen: " + (hyphen ? hyphen[0] : ""));
  assert.doesNotMatch(prose, /\b(ai|assistant|bots?|agents?)\b/i, label + " has no assistant or bot mentions");
  assert.doesNotMatch(text, /changenow|changelly|SUE-\d+|KA-\d+|\/workspace\//i, label + " has no forbidden mentions");
}

test("pay stablecoin explainer shows Testnet 10 Preview and Testnet caps with zero Beta strings", () => {
  const src = docsSrc("components/pay-stablecoin-explainer.tsx");
  assert.doesNotMatch(src, /beta/i, "explainer has zero Beta strings");
  assert.ok(src.includes(">Testnet 10 Preview</span>"), "badge reads Testnet 10 Preview");
  assert.ok(src.includes("Testnet caps: $250 per checkout, $2,500 per merchant per day, $10,000 global per day."), "caps notice reads Testnet caps");
  assert.ok(!src.includes("BetaCapsNotice"), "explainer no longer renders the stablecoin limits notice");
});

test("Guided Store Setup docs note is optional, network accurate, and clean", () => {
  const note = docsSrc("components/guided-store-setup-docs-note.tsx");
  for (const s of [
    "Guided Store Setup",
    "optional helper that sits alongside self serve setup",
    "never replaces self serve setup",
    "Guided Store Setup is live on both Testnet 10 and Mainnet.",
    "You can still test on Testnet 10 first before connecting Mainnet if you prefer.",
    "signed 15 minute one time plugin pairing code",
    "No admin REST keys are required.",
    "Pay Link Assisted is the default mode (Mode B)",
    "Payments Partner Dev Bridge (Mode A) is an opt in mode",
    "explicit per step confirmation",
    "2 consecutive failures",
    "one tap rollback",
  ]) assert.ok(note.includes(s), "docs note includes: " + s);
  assert.doesNotMatch(note, /not enabled on Mainnet|Testnet 10 only|IS_TESTNET/, "docs note has no outdated Mainnet gating");
  const noteNoCode = note.replace(/<code[\s\S]*?<\/code>/g, " ");
  const noteCopy = [...noteNoCode.matchAll(/>([^<>{}]+)</g)].map((m) => m[1].trim()).filter(Boolean)
    .concat([...note.matchAll(/"([^"\n]*(?:Setup|helper|minute|REST|Mode|rollback|failures|confirmation|Testnet)[^"\n]*)"/g)].map((m) => m[1]));
  assert.ok(noteCopy.length >= 8, "docs note copy strings collected");
  assertCleanProse(noteCopy.join("\n"), "guided-store-setup-docs-note.tsx copy");

  for (const [page, platform] of [
    ["app/docs/woocommerce/page.tsx", "woocommerce"],
    ["app/docs/shopify/page.tsx", "shopify"],
    ["app/docs/pay/page.tsx", "pay"],
    ["app/docs/gatekeeper/page.tsx", "gatekeeper"],
  ]) {
    assert.ok(docsSrc(page).includes('<GuidedStoreSetupDocsNote platform="' + platform + '"'), page + " renders the Guided Store Setup note");
  }
  for (const page of ["app/docs/woocommerce/page.tsx", "app/docs/shopify/page.tsx"]) {
    assert.ok(docsSrc(page).includes("<GuidedStoreSetupCta"), page + " keeps the optional helper entry");
  }
});

test("Guided Store Setup Markdown mirrors and llms-full.txt match the HTML docs on both networks", async () => {
  const { getDocMarkdown, llmsFullTxt } = await import("./docs-markdown.ts");
  for (const isTestnet of [true, false]) {
    for (const slug of ["woocommerce", "shopify", "pay", "gatekeeper"]) {
      const md = getDocMarkdown("/docs/" + slug, isTestnet) ?? "";
      const section = guidedSection(md);
      assert.ok(section, slug + " markdown documents Guided Store Setup");
      assert.ok(section.includes("optional helper that sits alongside self serve setup"), slug + " frames it as optional");
      assert.ok(section.includes("never replaces self serve setup"), slug + " keeps self serve setup");
      assert.ok(section.includes("Guided Store Setup is live on both Testnet 10 and Mainnet."), slug + " states live on both networks");
      assert.ok(section.includes("You can still test on Testnet 10 first before connecting Mainnet if you prefer."), slug + " keeps Testnet first guidance");
      assert.ok(!/not enabled on Mainnet|Testnet 10 only/i.test(section), slug + " has no outdated Mainnet gating");
      if (slug !== "shopify") assert.ok(section.includes("signed 15 minute one time plugin pairing code"), slug + " covers WooCommerce pairing");
      if (slug !== "woocommerce") assert.ok(section.includes("Pay Link Assisted is the default mode (Mode B)"), slug + " covers Shopify modes");
      assertCleanProse(section, slug + " markdown Guided Store Setup section");
    }
    const full = llmsFullTxt(isTestnet);
    assert.equal((full.match(/## Guided Store Setup/g) ?? []).length, 4, "llms-full.txt carries all four Guided Store Setup sections");
  }
});

test("README files document Guided Store Setup as an optional helper with clean prose", () => {
  const repo = join(root, "..", "..");
  for (const rel of ["README.md", "plugins/woocommerce-kasgate-pay/README.md", "plugins/shopify-kasgate-pay/README.md"]) {
    const text = readFileSync(join(repo, rel), "utf8");
    const i = text.indexOf("## Guided Store Setup (optional helper)") >= 0 ? text.indexOf("## Guided Store Setup (optional helper)") : text.indexOf("### Guided Store Setup (optional helper)");
    assert.ok(i >= 0, rel + " documents Guided Store Setup");
    const rest = text.slice(i + 3);
    const next = rest.search(/\n#{2,3} /);
    const section = next >= 0 ? rest.slice(0, next) : rest;
    assert.ok(section.includes("alongside self serve setup"), rel + " frames it as optional");
    assert.ok(section.includes("never replaces self serve setup"), rel + " keeps self serve setup");
    assert.ok(section.includes("Guided Store Setup is live on both Testnet 10 and Mainnet."), rel + " states live on both networks");
    assert.ok(section.includes("You can still test on Testnet 10 first before connecting Mainnet if you prefer."), rel + " keeps Testnet first guidance");
    assert.ok(!/not enabled on Mainnet|Testnet 10 only/i.test(section), rel + " has no outdated Mainnet gating");
    assertCleanProse(section, rel + " Guided Store Setup section");
  }
});


test("Guided Store Setup UI copy has no hardcoded Testnet 10 only or Mainnet not enabled claims", () => {
  const files = [
    "components/guided-store-setup-cta.tsx",
    "components/guided-store-setup-docs-note.tsx",
    "components/guided-store-setup-start.tsx",
    "components/guided-store-setup-wizard.tsx",
    "app/onboarding/assistant/page.tsx",
    "app/onboarding/assistant/[session_id]/page.tsx",
    "lib/guided-onboarding.ts",
  ];
  for (const f of files) {
    const src = docsSrc(f);
    assert.doesNotMatch(src, /not enabled on Mainnet|Mainnet not enabled|Testnet 10 only|only on Testnet 10/i, f + " has no outdated network gating copy");
  }
  // The disabled fallback stays intact for when the onboarding config returns enabled: false.
  for (const f of ["components/guided-store-setup-start.tsx", "components/guided-store-setup-wizard.tsx", "app/onboarding/assistant/[session_id]/page.tsx"]) {
    assert.ok(docsSrc(f).includes("Guided Store Setup is not enabled on this network yet"), f + " keeps the disabled fallback notice");
  }
});

// ---- Guided Store Setup sign in return paths -------------------------------------------------------------

test("Guided Store Setup return paths preserve platform, shopify_mode, and store_url", async () => {
  const g = await import("./guided-onboarding.ts");
  const draft = { platform: "shopify", shopify_mode: "partner_bridge", store_url: "https://shop.example.com/store?a=1&b=2" };
  const back = g.buildGuidedAssistantPath(draft);
  assert.ok(back.startsWith("/onboarding/assistant?"));
  const backParams = new URLSearchParams(back.split("?")[1]);
  assert.equal(backParams.get("platform"), "shopify");
  assert.equal(backParams.get("shopify_mode"), "partner_bridge");
  assert.equal(backParams.get("store_url"), draft.store_url);

  const signIn = g.buildGuidedSignInPath(draft);
  assert.ok(signIn.startsWith("/login?next="));
  const loginNext = new URLSearchParams(signIn.split("?")[1]).get("next");
  assert.equal(loginNext, back);
  assert.equal(g.resolveGuidedLoginReturn("?next=" + encodeURIComponent(back), "/dashboard"), back);

  const create = g.buildGuidedCreateAccountPath(draft);
  assert.ok(create.startsWith("/onboarding?path=store&next=guided&"));
  assert.equal(g.guidedReturnPathFromNextGuided(create.split("?")[1]), back);

  const woo = g.buildGuidedCreateAccountPath({ platform: "woocommerce", shopify_mode: "partner_bridge", store_url: "https://woo.example.com" });
  assert.ok(!woo.includes("shopify_mode"), "WooCommerce return omits shopify_mode");
  assert.equal(new URLSearchParams(g.guidedReturnPathFromNextGuided(woo.split("?")[1]).split("?")[1]).get("store_url"), "https://woo.example.com");

  assert.equal(g.guidedReturnPathFromNextGuided("path=store"), null);
  assert.equal(g.guidedReturnPathFromNextGuided("next=dashboard"), null);
  assert.deepEqual(g.readGuidedSetupDraftFromSearch("platform=SHOPIFY&shopify_mode=weird&store_url=%3Cscript%3E"), {
    platform: "shopify",
    shopify_mode: "pay_link",
    store_url: "",
  });
});

test("Guided Store Setup return paths reject open redirects", async () => {
  const g = await import("./guided-onboarding.ts");
  for (const bad of [
    "https://evil.example/onboarding/assistant",
    "//evil.example/onboarding/assistant",
    "/\\evil.example",
    "/dashboard",
    "/onboarding/assistant/../../dashboard",
    "/onboarding/assistant/abc",
    "/onboarding/assistant?store_url=<x>",
    "/onboarding/assistant#frag",
    "onboarding/assistant",
    "",
    null,
  ]) {
    assert.equal(g.safeGuidedReturnPath(bad), null, "rejected: " + String(bad));
  }
  assert.equal(g.safeGuidedReturnPath("/onboarding/assistant"), "/onboarding/assistant");
  assert.equal(
    g.safeGuidedReturnPath("/onboarding/assistant?platform=shopify&shopify_mode=partner_bridge&store_url=https%3A%2F%2Fshop.example.com"),
    "/onboarding/assistant?platform=shopify&shopify_mode=partner_bridge&store_url=https%3A%2F%2Fshop.example.com",
  );
  assert.equal(g.resolveGuidedLoginReturn("?next=https%3A%2F%2Fevil.example", "/dashboard"), "/dashboard");
  assert.equal(g.resolveGuidedLoginReturn("?next=%2F%2Fevil.example", "/dashboard"), "/dashboard");
  assert.equal(g.resolveGuidedLoginReturn("?next=%2Fdashboard%3Ftab%3Dshowcase", "/dashboard?tab=showcase"), "/dashboard?tab=showcase");
  assert.equal(g.resolveGuidedLoginReturn("?next=guided&platform=woocommerce&store_url=https%3A%2F%2Fwoo.example.com", "/dashboard"), "/onboarding/assistant?platform=woocommerce&store_url=https%3A%2F%2Fwoo.example.com");
  assert.equal(
    g.resolveGuidedLoginReturn("?returnTo=" + encodeURIComponent("/onboarding/assistant?platform=shopify"), "/dashboard"),
    "/onboarding/assistant?platform=shopify&shopify_mode=pay_link",
  );
});

test("Guided Store Setup draft survives a sessionStorage round trip", async () => {
  const g = await import("./guided-onboarding.ts");
  const draft = { platform: "shopify", shopify_mode: "partner_bridge", store_url: "https://shop.example.com" };
  assert.deepEqual(g.parseGuidedSetupDraft(g.serializeGuidedSetupDraft(draft)), draft);
  assert.equal(g.parseGuidedSetupDraft("not json"), null);
  assert.equal(g.parseGuidedSetupDraft(null), null);
});

test("unauthenticated Guided Store Setup start never silently bounces and explains sign in", () => {
  const start = readFileSync(join(root, "components/guided-store-setup-start.tsx"), "utf8");
  assert.doesNotMatch(start, /router\.push\(\s*[`"']\/onboarding\?path=store&next=guided/);
  assert.match(start, /err\.status === 401/);
  assert.match(start, /setNeedsSignIn\(true\)/);
  assert.match(start, /guided-store-setup-sign-in-callout/);
  assert.match(start, /Create a free merchant account/);
  assert.match(start, /sessionStorage/);
  assert.match(start, /buildGuidedSignInPath/);
  assert.match(start, /buildGuidedCreateAccountPath/);

  const page = readFileSync(join(root, "app/onboarding/assistant/page.tsx"), "utf8");
  assert.match(page, /readSessionToken/);
  assert.match(page, /signedIn=\{signedIn\}/);

  const onboarding = readFileSync(join(root, "app/onboarding/page.tsx"), "utf8");
  assert.match(onboarding, /guidedReturnPathFromNextGuided/);
  assert.match(onboarding, /if \(guidedReturnPath && merchant\) redirect\(guidedReturnPath\)/);

  const wizard = readFileSync(join(root, "components/onboarding-wizard.tsx"), "utf8");
  assert.match(wizard, /router\.replace\(guidedReturnPath \?\? "\/dashboard#dash-payout"\)/);
  assert.match(wizard, /router\.replace\(guidedReturnPath \?\? "\/dashboard"\)/);

  const login = readFileSync(join(root, "components/login-form.tsx"), "utf8");
  assert.match(login, /resolveGuidedLoginReturn/);

  const copy = [...start.matchAll(/>([^<>{}]+)</g)].map((m) => m[1].trim()).filter(Boolean).join("\n");
  assert.doesNotMatch(copy, /[\u2014\u2013]/);
  assert.doesNotMatch(copy, /\bbeta\b|\bv2\b/i);
  for (const line of copy.split("\n")) assert.equal(/[A-Za-z0-9]-[A-Za-z]/.test(line), false, "prose hyphen: " + line);
});
