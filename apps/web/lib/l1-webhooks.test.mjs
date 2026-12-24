import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  clampDeliveriesLimit,
  formatSompiAsKas,
  isStrictUuid,
  isValidKaspaL1Address,
  isValidL1WebhookTargetUrl,
  parsePaymentRequiredHeader,
  sanitizePaymentHeader,
  truncateMiddle,
  validateBillingMode,
  validateL1WebhookEvents,
  validateMinConfirmations,
  validatePatchStatus,
} from "./l1-webhooks.ts";
import { PUBLIC_ROUTES, llmsTxt } from "./seo.ts";

const root = fileURLToPath(new URL("..", import.meta.url));

test("isStrictUuid accepts canonical UUIDs and rejects traversal or junk", () => {
  assert.equal(isStrictUuid("3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b"), true);
  assert.equal(isStrictUuid("3F9A1C82-7B4D-4E91-A210-6C5D8E9F0A1B"), true);
  for (const bad of [
    "",
    "not-a-uuid",
    "../subscriptions",
    "3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b/deliveries",
    "3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b?x=1",
    "3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1g",
    null,
    undefined,
  ]) {
    assert.equal(isStrictUuid(bad), false, "expected rejection for: " + String(bad));
  }
});

test("isValidL1WebhookTargetUrl enforces https:// URLs only", () => {
  assert.equal(isValidL1WebhookTargetUrl("https://api.example.com/webhooks/kaspa"), true);
  assert.equal(isValidL1WebhookTargetUrl("https://hooks.merchant.io:8443/l1?v=1"), true);
  for (const bad of [
    "http://api.example.com/webhooks",
    "javascript:alert(1)",
    "https://api.example.com/with space",
    "not a url",
    "",
    "https://" + "a".repeat(2050) + ".com",
  ]) {
    assert.equal(isValidL1WebhookTargetUrl(bad), false, "expected rejection for: " + bad);
  }
});

test("isValidKaspaL1Address enforces network prefix when specified", () => {
  const mainnet = "kaspa:qz0s7v8x9y2m3n4p5q6r7s8t9u0v1w2x3y4z5a6b7c8d9e0f1g2h3j4k5l";
  const testnet = "kaspatest:qz0s7v8x9y2m3n4p5q6r7s8t9u0v1w2x3y4z5a6b7c8d9e0f1g2h3j4k5l";
  assert.equal(isValidKaspaL1Address(mainnet, false), true);
  assert.equal(isValidKaspaL1Address(mainnet, true), false);
  assert.equal(isValidKaspaL1Address(testnet, true), true);
  assert.equal(isValidKaspaL1Address(testnet, false), false);
  assert.equal(isValidKaspaL1Address("kaspa:short", false), false);
  assert.equal(isValidKaspaL1Address("btc:1234", false), false);
});

test("validateL1WebhookEvents enforces allowlist and deduplicates", () => {
  assert.deepEqual(validateL1WebhookEvents(["utxo.incoming", "utxo.incoming", "utxo.confirmed"]), {
    ok: true,
    events: ["utxo.incoming", "utxo.confirmed"],
  });
  assert.equal(validateL1WebhookEvents([]).ok, false);
  assert.equal(validateL1WebhookEvents(["utxo.unknown"]).ok, false);
  assert.equal(validateL1WebhookEvents("utxo.incoming").ok, false);
});

test("validateMinConfirmations accepts integers 1..1000 only", () => {
  assert.deepEqual(validateMinConfirmations(1), { ok: true, value: 1 });
  assert.deepEqual(validateMinConfirmations("1000"), { ok: true, value: 1000 });
  for (const bad of [0, -1, 1001, 1.5, "abc", null, undefined]) {
    assert.equal(validateMinConfirmations(bad).ok, false, "expected rejection for: " + String(bad));
  }
});

test("validateBillingMode and validatePatchStatus validate enums cleanly", () => {
  assert.deepEqual(validateBillingMode(undefined), { ok: true, value: undefined });
  assert.deepEqual(validateBillingMode("prepaid"), { ok: true, value: "prepaid" });
  assert.deepEqual(validateBillingMode("402"), { ok: true, value: "402" });
  assert.equal(validateBillingMode("invoice").ok, false);

  assert.deepEqual(validatePatchStatus("active"), { ok: true, value: "active" });
  assert.deepEqual(validatePatchStatus("paused"), { ok: true, value: "paused" });
  assert.equal(validatePatchStatus("deleted").ok, false);
});

test("clampDeliveriesLimit clamps to 1..100 with default 25", () => {
  assert.equal(clampDeliveriesLimit(null), 25);
  assert.equal(clampDeliveriesLimit(""), 25);
  assert.equal(clampDeliveriesLimit("abc"), 25);
  assert.equal(clampDeliveriesLimit("0"), 1);
  assert.equal(clampDeliveriesLimit("10"), 10);
  assert.equal(clampDeliveriesLimit("250"), 100);
});

test("sanitizePaymentHeader rejects control characters and trims cleanly", () => {
  assert.equal(sanitizePaymentHeader("  tok_abc123  "), "tok_abc123");
  assert.equal(sanitizePaymentHeader("tok\r\nX-Injected: 1"), null);
  assert.equal(sanitizePaymentHeader(""), null);
  assert.equal(sanitizePaymentHeader("a".repeat(4097)), null);
});

test("parsePaymentRequiredHeader parses base64url JSON, plain JSON, and body fallbacks", () => {
  const challengeObj = {
    accepts: [
      {
        network: "kaspa:testnet-10",
        amount: "500000000",
        payTo: "kaspatest:qz0s7v8x9y2m3n4p5q6r7s8t9u0v1w2x3y4z5a6b7c8d9e0f1g2h3j4k5l",
        memo: "l1-webhook-sub",
      },
    ],
  };
  const b64url = Buffer.from(JSON.stringify(challengeObj), "utf8").toString("base64url");
  const parsed = parsePaymentRequiredHeader(b64url);
  assert.equal(parsed.amountSompi, "500000000");
  assert.equal(parsed.payTo, "kaspatest:qz0s7v8x9y2m3n4p5q6r7s8t9u0v1w2x3y4z5a6b7c8d9e0f1g2h3j4k5l");
  assert.equal(parsed.network, "kaspa:testnet-10");
  assert.equal(parsed.memo, "l1-webhook-sub");

  const fromBody = parsePaymentRequiredHeader(null, {
    create_fee_sompi: "100000000",
    error: "Payment required",
  });
  assert.equal(fromBody.amountSompi, "100000000");
  assert.equal(fromBody.message, "Payment required");
});

test("formatSompiAsKas and truncateMiddle format values cleanly", () => {
  assert.equal(formatSompiAsKas("60000000"), "0.6 KAS");
  assert.equal(formatSompiAsKas(100_000_000), "1 KAS");
  assert.equal(formatSompiAsKas(null), "0 KAS");
  assert.equal(truncateMiddle("short"), "short");
  assert.equal(
    truncateMiddle("kaspatest:qz0s7v8x9y2m3n4p5q6r7s8t9u0v1w2x3y4z5a6b7c8d9e0f1g2h3j4k5l", 14, 6),
    "kaspatest:qz0s...3j4k5l",
  );
});

test("docs and llms.txt include /docs/kaspa-l1 and keep /p/kcc20-decode scoped to Testnet 10 only", () => {
  assert.ok(PUBLIC_ROUTES.includes("/docs/kaspa-l1"), "sitemap includes /docs/kaspa-l1");
  const mainLlms = llmsTxt(false);
  const tnLlms = llmsTxt(true);

  assert.ok(mainLlms.includes("/docs/kaspa-l1"), "mainnet llms.txt links /docs/kaspa-l1");
  assert.ok(mainLlms.includes("/p/kaspa-utxos"), "mainnet llms.txt lists /p/kaspa-utxos");
  assert.ok(mainLlms.includes("/p/kaspa-tx-decode"), "mainnet llms.txt lists /p/kaspa-tx-decode");
  assert.ok(
    !mainLlms.includes("https://gw.kasgate.app/p/kcc20-decode"),
    "mainnet llms.txt must never advertise /p/kcc20-decode on Mainnet gateway",
  );
  assert.ok(
    mainLlms.includes("/p/kcc20-decode is available on Testnet 10 only"),
    "mainnet llms.txt scopes /p/kcc20-decode to Testnet 10 only",
  );

  assert.ok(tnLlms.includes("/docs/kaspa-l1"), "testnet llms.txt links /docs/kaspa-l1");
  assert.ok(
    tnLlms.includes("https://gw-testnet.kasgate.app/p/kcc20-decode"),
    "testnet llms.txt lists /p/kcc20-decode on Testnet 10 gateway",
  );

  for (const rel of [
    "components/l1-webhooks-panel.tsx",
    "app/docs/kaspa-l1/page.tsx",
  ]) {
    const src = readFileSync(join(root, rel), "utf8");
    assert.doesNotMatch(src, /[\u2014\u2013]/, rel + " must not contain em or en dashes");
  }
});
