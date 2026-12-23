import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  computeSalesSummary,
  deriveOnboardingChecklist,
  kaspaTxExplorerUrl,
  payOrderSignedReceiptHref,
  resolveDashboardTabForHash,
} from "./dashboard-ux.ts";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("Pillar 1: homepage has Choose your path split, collapsible Technical & pricing details, and For AI Agents discovery", () => {
  const home = src("app/page.tsx");
  assert.ok(home.includes("Choose your path"), "homepage renders Choose your path heading");
  assert.ok(home.includes("Accept payments for my store"), "store path card present");
  assert.ok(home.includes("Monetize an API or AI agent"), "API/agent path card present");
  assert.ok(home.includes('href="/dashboard#dash-pay"'), "store path links to /dashboard#dash-pay");
  assert.ok(home.includes('href="/docs/gatekeeper"'), "API path links to /docs/gatekeeper");
  assert.ok(home.includes("data-technical-details"), "collapsible Technical & pricing details block present");
  assert.ok(home.includes("<details"), "uses native collapsible details element");
  assert.ok(home.includes("Technical &amp; pricing details"), "collapsible block has expected heading");
  assert.ok(home.includes("<AiAgentsDiscovery"), "homepage renders For AI Agents discovery block");

  // Hero subheadline is de-jargoned (no 10 BPS BlockDAG in hero subhead)
  const heroEnd = home.indexOf("data-choose-path");
  const heroSlice = home.slice(0, heroEnd);
  assert.ok(!heroSlice.includes("10 BPS BlockDAG"), "10 BPS BlockDAG moved out of top hero");
  assert.ok(!heroSlice.includes("0.2 KAS min fee output"), "protocol fee math moved out of top hero");
});

test("Pillar 1 & 3: AiAgentsDiscovery exposes /llms.txt, /openapi.json, and live HTTP 402 curl with CopyButton", () => {
  const comp = src("components/ai-agents-discovery.tsx");
  assert.ok(comp.includes("For AI Agents"), "heading present");
  assert.ok(comp.includes("/llms.txt"), "llms.txt present");
  assert.ok(comp.includes("/openapi.json"), "openapi.json present");
  assert.ok(comp.includes("/p/gatekeeper/l1/network"), "live HTTP 402 endpoint present");
  assert.ok(comp.includes("CopyButton"), "uses CopyButton for one-click copy");

  const docs = src("app/docs/page.tsx");
  assert.ok(docs.includes("<AiAgentsDiscovery"), "/docs renders AiAgentsDiscovery");
});

test("Pillar 2: deriveOnboardingChecklist derives 3 steps strictly from real fetched state", () => {
  const empty = deriveOnboardingChecklist({
    kaspaAddress: "",
    payLinks: [],
    posPins: [],
    confirmedPaymentCount: 0,
    isTestnet: false,
  });
  assert.equal(empty.totalCount, 3);
  assert.equal(empty.completedCount, 0);
  assert.equal(empty.allDone, false);
  assert.deepEqual(
    empty.steps.map((s) => s.done),
    [false, false, false],
  );
  assert.equal(empty.steps[2].actionHref, "/pos");

  const partial = deriveOnboardingChecklist({
    kaspaAddress: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
    payLinks: [{ slug: "coffee-5", status: "active" }],
    posPins: [],
    confirmedPaymentCount: 0,
    isTestnet: false,
  });
  assert.equal(partial.completedCount, 2);
  assert.equal(partial.allDone, false);
  assert.equal(partial.steps[2].actionHref, "/pay/coffee-5");

  const complete = deriveOnboardingChecklist({
    kaspaAddress: "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
    payLinks: [],
    posPins: [{ id: "pin-1", is_active: true, revoked_at: null }],
    confirmedPaymentCount: 3,
    isTestnet: false,
  });
  assert.equal(complete.completedCount, 3);
  assert.equal(complete.allDone, true);
});

test("Pillar 2: resolveDashboardTabForHash keeps #dash-pay on Store / Payments and developer hashes on Developers", () => {
  assert.equal(resolveDashboardTabForHash(""), "store");
  assert.equal(resolveDashboardTabForHash("#dash-pay"), "store");
  assert.equal(resolveDashboardTabForHash("#dash-payout"), "store");
  assert.equal(resolveDashboardTabForHash("#dash-overview"), "store");
  assert.equal(resolveDashboardTabForHash("#dash-endpoints"), "developers");
  assert.equal(resolveDashboardTabForHash("#dash-settlements"), "developers");
  assert.equal(resolveDashboardTabForHash("#dash-api-keys"), "developers");
  assert.equal(resolveDashboardTabForHash("#dash-integrations"), "developers");
});

test("Pillar 2: computeSalesSummary derives honest zeroed and populated USD/KAS totals", () => {
  const zero = computeSalesSummary({ payOrdersSummary: null, analytics: null });
  assert.equal(zero.confirmedPayments, 0);
  assert.equal(zero.totalUsdFormatted, "$0.00");
  assert.equal(zero.totalKasFormatted, "0 KAS");

  const populated = computeSalesSummary({
    payOrdersSummary: {
      gross_usd: "42.50",
      net_settlement_kas: "350.25",
      by_reconciliation_status: { pending: 1, kas_confirmed: 2, stablecoin_settled: 1, reconciled: 0 },
    },
    analytics: {
      merchant_id: "m1",
      network: "kaspa:mainnet",
      period_start: "2026-12-01T00:00:00Z",
      period_end: "2026-12-23T00:00:00Z",
      total_calls: 4,
      gross_sompi: "500000000",
      merchant_sompi: "495000000",
      fee_sompi: "5000000",
      usd_value: "1.50",
      daily: [],
      by_endpoint: [],
    },
  });
  assert.equal(populated.confirmedPayments, 7);
  assert.equal(populated.totalUsdFormatted, "$44.00");
  assert.equal(populated.totalKasFormatted, "355.2 KAS");
});

test("Pillar 2: kaspaTxExplorerUrl and payOrderSignedReceiptHref gate links strictly", () => {
  const txid = "a".repeat(64);
  assert.equal(kaspaTxExplorerUrl(txid, false), "https://explorer.kaspa.org/txs/" + txid);
  assert.equal(kaspaTxExplorerUrl(txid, true), "https://tn10.kaspa.stream/txs/" + txid);
  assert.equal(kaspaTxExplorerUrl("not-a-txid", false), null);
  assert.equal(kaspaTxExplorerUrl(null, false), null);

  assert.equal(
    payOrderSignedReceiptHref({
      session_id: "s1",
      reconciliation_status: "kas_confirmed",
      kas_tx_id: txid,
      receipt: null,
    }),
    null,
    "explicit null receipt never renders signed receipt link",
  );

  assert.equal(
    payOrderSignedReceiptHref({
      session_id: "s2",
      reconciliation_status: "kas_confirmed",
      kas_tx_id: txid,
      receipt: { version: "kasgate-receipt-v1", signature: "sig" },
    }),
    "/v1/receipts/" + txid,
  );
});

test("Pillar 4: Mainnet Beta sweep and zero em/en dashes in refreshed public pages", () => {
  for (const file of [
    "app/page.tsx",
    "app/pay/page.tsx",
    "app/docs/page.tsx",
    "components/pay-stablecoin-explainer.tsx",
    "components/site-chrome.tsx",
    "components/ai-agents-discovery.tsx",
    "components/dashboard-client.tsx",
  ]) {
    const content = src(file);
    assert.ok(!/Mainnet Beta/i.test(content), file + " must not contain Mainnet Beta");
    assert.ok(!/[—–]/.test(content), file + " must not contain em or en dashes");
  }
});
