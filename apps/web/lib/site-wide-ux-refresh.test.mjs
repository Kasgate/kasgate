import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  computeSalesSummary,
  deriveOnboardingChecklist,
  sumConfirmedPayOrders,
  kaspaTxExplorerUrl,
  payOrderSignedReceiptHref,
  resolveDashboardTabForHash,
} from "./dashboard-ux.ts";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("Pillar 1: homepage has Choose your path split, collapsible Technical & pricing details, and For AI Agents discovery", () => {
  const home = src("app/page.tsx");
  assert.ok(home.includes("Choose your path"), "homepage renders Choose your path heading");
  assert.ok(home.includes("Accept payments for my store"), "store path card present");
  assert.ok(home.includes("Monetize an API or autonomous agent"), "API/agent path card present");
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
  assert.ok(comp.includes("/p/gatekeeper/l1/network"), "mainnet live HTTP 402 endpoint present");
  assert.ok(comp.includes("/p/demo-httpbin"), "testnet live HTTP 402 endpoint present");
  assert.match(
    comp,
    /const live402Path = IS_TESTNET \? "\/p\/demo-httpbin" : "\/p\/gatekeeper\/l1\/network";/,
    "curl path is network aware: /p/demo-httpbin on testnet, /p/gatekeeper/l1/network on mainnet",
  );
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

const ANALYTICS_30D = {
  merchant_id: "m1",
  network: "kaspa:mainnet",
  period_start: "2026-11-24T00:00:00Z",
  period_end: "2026-12-23T00:00:00Z",
  total_calls: 4,
  gross_sompi: "500000000",
  merchant_sompi: "495000000",
  fee_sompi: "5000000",
  usd_value: "1.50",
  daily: [],
  by_endpoint: [],
};

test("Pillar 2: computeSalesSummary derives honest zeroed and populated USD/KAS totals", () => {
  const zero = computeSalesSummary({ confirmedPayOrders: null, analytics: null });
  assert.equal(zero.confirmedPayments, 0);
  assert.equal(zero.totalUsdFormatted, "$0.00");
  assert.equal(zero.totalKasFormatted, "0 KAS");

  const payOrders = [
    { session_id: "c1", reconciliation_status: "kas_confirmed", amount_usd: "20.00", net_settlement_kas: "190.25" },
    { session_id: "c2", reconciliation_status: "stablecoin_settled", amount_usd: "12.50", net_settlement_kas: "120" },
    { session_id: "c3", reconciliation_status: "reconciled", amount_usd: "10.00", net_settlement_kas: "40" },
  ];
  const populated = computeSalesSummary({
    confirmedPayOrders: sumConfirmedPayOrders(payOrders),
    analytics: ANALYTICS_30D,
  });
  assert.equal(populated.confirmedPayments, 7);
  assert.equal(populated.totalUsdFormatted, "$44.00");
  assert.equal(populated.totalKasFormatted, "355.2 KAS");
});

test("QA 4: pending, unpaid, expired, and failed Pay orders are excluded from USD and KAS sales totals", () => {
  const orders = [
    { session_id: "p1", status: "pending", reconciliation_status: "pending", amount_usd: "99.00", net_settlement_kas: "900" },
    { session_id: "p2", status: "expired", reconciliation_status: "pending", amount_usd: "50.00", net_settlement_kas: "450" },
    { session_id: "p3", status: "failed", reconciliation_status: "failed", amount_usd: "25.00", net_settlement_kas: "200" },
    { session_id: "c1", status: "settled", reconciliation_status: "kas_confirmed", amount_usd: "10.00", net_settlement_kas: "100" },
    { session_id: "c2", status: "settled", reconciliation_status: "reconciled", amount_usd: "5.00", net_settlement_kas: "50" },
  ];
  const totals = sumConfirmedPayOrders(orders);
  assert.equal(totals.confirmedOrders, 2);
  assert.equal(totals.grossUsd, 15);
  assert.equal(totals.netKas, 150);

  const summary = computeSalesSummary({ confirmedPayOrders: totals, analytics: null });
  assert.equal(summary.confirmedPayments, 2);
  assert.equal(summary.totalUsdFormatted, "$15.00");
  assert.equal(summary.totalKasFormatted, "150 KAS");

  const pendingOnly = computeSalesSummary({ confirmedPayOrders: sumConfirmedPayOrders(orders.slice(0, 3)), analytics: null });
  assert.equal(pendingOnly.confirmedPayments, 0);
  assert.equal(pendingOnly.totalUsdFormatted, "$0.00");
  assert.equal(pendingOnly.totalKasFormatted, "0 KAS");

  // The dashboard loads confirmed statuses only and never feeds the all-orders gateway summary into the cards.
  const dash = src("components/dashboard-client.tsx");
  assert.ok(!dash.includes("payOrdersSummary"), "dashboard no longer totals the all-orders summary");
  assert.ok(dash.includes('"/api/pay/orders?status=" + status'), "dashboard requests orders filtered by confirmed status");
  assert.ok(dash.includes("sumConfirmedPayOrders(orders)"), "dashboard sums only confirmed orders");
});

test("QA 1: payOrderSignedReceiptHref gates on receipt_proof from GET /v1/pay/orders", () => {
  const txid = "a".repeat(64);
  assert.equal(kaspaTxExplorerUrl(txid, false), "https://explorer.kaspa.org/txs/" + txid);
  assert.equal(kaspaTxExplorerUrl(txid, true), "https://tn10.kaspa.stream/txs/" + txid);
  assert.equal(kaspaTxExplorerUrl("not-a-txid", false), null);
  assert.equal(kaspaTxExplorerUrl(null, false), null);

  // Real GET /v1/pay/orders row shape: signed receipt lives in receipt_proof.
  const proof = { scheme: "kasgate-receipt-v1", signature: "sig", public_key: "pk" };
  assert.equal(
    payOrderSignedReceiptHref({
      session_id: "s1",
      status: "settled",
      reconciliation_status: "kas_confirmed",
      kas_tx_id: txid,
      receipt_id: "rcpt_1",
      receipt_proof: proof,
      itemized_receipt: { receipt_id: "rcpt_1", gross_usd: "10.00" },
    }),
    "/v1/receipts/" + txid,
  );

  assert.equal(
    payOrderSignedReceiptHref({
      session_id: "s2",
      reconciliation_status: "kas_confirmed",
      kas_tx_id: txid,
      receipt_proof: null,
      itemized_receipt: { receipt_id: "rcpt_2", gross_usd: "10.00" },
    }),
    null,
    "itemized_receipt alone never renders the signed receipt link",
  );

  assert.equal(
    payOrderSignedReceiptHref({
      session_id: "s3",
      reconciliation_status: "kas_confirmed",
      kas_tx_id: txid,
      receipt: { version: "kasgate-receipt-v1", signature: "sig" },
      receipt_proof: null,
    }),
    null,
    "receipt alone never renders the signed receipt link",
  );

  assert.equal(
    payOrderSignedReceiptHref({ session_id: "s4", reconciliation_status: "pending", kas_tx_id: null, receipt_proof: proof }),
    null,
    "no valid KAS txid means no signed receipt link",
  );
});

test("QA 2: dashboard keeps both tab panels mounted with ARIA tab wiring", () => {
  const dash = src("components/dashboard-client.tsx");
  assert.ok(!dash.includes('activeTab === "store" ? ('), "panels are not conditionally unmounted");
  for (const tab of ["store", "developers"]) {
    assert.ok(dash.includes('id="dashboard-tab-' + tab + '"'), tab + " tab has id");
    assert.ok(dash.includes('aria-controls="dashboard-panel-' + tab + '"'), tab + " tab controls its panel");
    assert.ok(dash.includes('id="dashboard-panel-' + tab + '"'), tab + " panel has id");
    assert.ok(dash.includes('aria-labelledby="dashboard-tab-' + tab + '"'), tab + " panel labelled by its tab");
  }
  assert.equal((dash.match(/role="tabpanel"/g) ?? []).length, 2, "both panels rendered as tabpanels");
  assert.ok(dash.includes('hidden={activeTab !== "store"}'), "store panel hidden via attribute when inactive");
  assert.ok(dash.includes('hidden={activeTab !== "developers"}'), "developers panel hidden via attribute when inactive");
});

test("Pillar 4 and QA 8: Mainnet Beta sweep and zero em/en dashes in refreshed public pages", () => {
  for (const file of [
    "app/page.tsx",
    "app/pay/page.tsx",
    "app/docs/page.tsx",
    "components/pay-stablecoin-explainer.tsx",
    "components/site-chrome.tsx",
    "components/ai-agents-discovery.tsx",
    "components/dashboard-client.tsx",
    "components/kasgate-pay-sandbox.tsx",
    "components/channels-panel.tsx",
  ]) {
    const content = src(file);
    assert.ok(!/Mainnet Beta/i.test(content), file + " must not contain Mainnet Beta");
    assert.ok(!/[—–]/.test(content), file + " must not contain em or en dashes");
  }
});
