import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import {
  computeSalesSummary,
  deriveOnboardingChecklist,
  sumConfirmedPayOrders,
  kaspaTxExplorerUrl,
  payOrderSignedReceiptHref,
  resolveDashboardTabForHash,
  resolveDashboardTabForQuery,
} from "./dashboard-ux.ts";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("Pillar 1: homepage has Choose your path split, collapsible Technical & pricing details, and For AI Agents discovery", () => {
  const landing = src("app/page.tsx");
  const home = src("app/developers/page.tsx");
  assert.ok(landing.includes("For businesses") && landing.includes('href="/business"'), "business path present");
  assert.ok(landing.includes("For developers and AI agents") && landing.includes('href="/developers"'), "developer path present");
  assert.ok(home.includes("Monetize an API or autonomous agent"), "API/agent path card present");
  assert.ok(landing.includes('merchantCtaHref((await readSessionToken()) !== null, "/dashboard#dash-pay")'), "store dashboard link keeps /dashboard#dash-pay for signed in merchants");
  assert.ok(landing.includes("href={merchantHref}"), "store dashboard link uses the session aware destination");
  assert.ok(home.includes('href="/docs/gatekeeper"'), "API path links to /docs/gatekeeper");
  assert.ok(home.includes("data-technical-details"), "collapsible Technical & pricing details block present");
  assert.ok(home.includes("<details"), "uses native collapsible details element");
  assert.ok(home.includes("Technical &amp; pricing details"), "collapsible block has expected heading");
  assert.ok(home.includes("<AiAgentsDiscovery"), "homepage renders For AI Agents discovery block");

  // Hero subheadline is de-jargoned (no 10 BPS BlockDAG in hero subhead)
  const heroEnd = landing.indexOf("data-choose-path");
  const heroSlice = landing.slice(0, heroEnd);
  assert.ok(!heroSlice.includes("10 BPS BlockDAG"), "10 BPS BlockDAG moved out of top hero");
  assert.ok(!heroSlice.includes("0.2 KAS min fee output"), "protocol fee math moved out of top hero");
});

test("Pillar 1 & 3: AiAgentsDiscovery exposes /llms.txt, /openapi.json, and live HTTP 402 curl with CopyButton", () => {
  const comp = src("components/ai-agents-discovery.tsx");
  assert.ok(comp.includes("For Agents"), "heading present");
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
  assert.equal(zero.totalKasFormatted, "0.00000000 KAS");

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
  assert.equal(populated.totalKasFormatted, "355.20000000 KAS");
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
  assert.equal(summary.totalKasFormatted, "150.00000000 KAS");

  const pendingOnly = computeSalesSummary({ confirmedPayOrders: sumConfirmedPayOrders(orders.slice(0, 3)), analytics: null });
  assert.equal(pendingOnly.confirmedPayments, 0);
  assert.equal(pendingOnly.totalUsdFormatted, "$0.00");
  assert.equal(pendingOnly.totalKasFormatted, "0.00000000 KAS");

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

// ---------------------------------------------------------------- checkout preview: Mainnet merchant payout rails

const PREVIEW_MODAL = "components/checkout-preview-modal.tsx";

test("checkout preview: all 5 live Mainnet merchant payout rails are listed and selectable", () => {
  const modal = src(PREVIEW_MODAL);
  const expected = [
    ['"kas"', "Kaspa (KAS)"],
    ['"usdc:base"', "USDC (Base)"],
    ['"usdt:base"', "USDT (Base)"],
    ['"usdt:bnb"', "USDT (BNB)"],
    ['"usdt:solana"', "USDT (Solana)"],
  ];
  for (const [id, label] of expected) {
    assert.ok(modal.includes("id: " + id + ", label: \"" + label + "\""), label + " rail (" + id + ") is defined");
  }
  // Rails render from the filtered list and each button selects its rail.
  assert.match(modal, /visibleRails\.map\(/, "rail buttons render from visibleRails");
  assert.match(modal, /data-preview-rail=\{option\.id\}/, "each rail button carries its rail id");
  assert.match(modal, /onClick=\{\(\) => setRail\(option\.id\)\}/, "each rail button is selectable");
  // Mainnet must not force the active rail back to KAS.
  assert.ok(!modal.includes('IS_TESTNET ? rail : "kas"'), "Mainnet no longer pins the preview to KAS only");
});

test("checkout preview: kUSDT stays strictly Testnet 10 only", () => {
  const modal = src(PREVIEW_MODAL);
  assert.match(modal, /id: "kusdt", label: "kUSDT \(Kaspa\)"[^\n]*testnetOnly: true/, "kUSDT rail is marked testnet only");
  assert.match(
    modal,
    /PREVIEW_RAILS\.filter\(\(option\) => IS_TESTNET \|\| !option\.testnetOnly\)/,
    "testnet only rails are filtered out unless IS_TESTNET",
  );
  assert.match(modal, /rail === "kusdt" && !IS_TESTNET \? "kas" : rail/, "kUSDT can never be the active rail on Mainnet");
  assert.match(modal, /asset=kusdt-tn10/, "kUSDT preview URI keeps its Testnet 10 asset tag");
});

test("checkout preview: buyers pay KAS on Kaspa L1 and merchants receive KAS or auto settled stablecoins", () => {
  const modal = src(PREVIEW_MODAL);
  assert.ok(
    modal.includes("Buyers pay in KAS on Kaspa L1, while merchants choose to receive KAS directly or auto settled USDC or USDT."),
    "settlement copy explains buyer KAS payment and merchant payout choice",
  );
  assert.ok(modal.includes("data-preview-settlement-copy"), "settlement copy is rendered in the modal");
  assert.ok(modal.includes("Direct non custodial KAS settlement straight to the merchant Kaspa wallet"), "KAS rail shows direct settlement");
  assert.ok(modal.includes("Merchant receives auto settled"), "stablecoin rails show auto settled merchant payout");
  assert.ok(modal.includes("Buyer pays the KAS amount on Kaspa L1"), "stablecoin rails keep the buyer payment in KAS");
  assert.ok(modal.includes("~$"), "stablecoin merchant payout is shown as an approximate USD amount");
  // QR stays the plain Kaspa address and the URI stays a KAS L1 payment URI for non kUSDT rails.
  // The plain sample address stays available through the Plain address QR fallback and copy buttons.
  assert.match(modal, /buildPlainKaspaQrAddress\(\{ address: sampleAddress/, "plain address fallback is built from the sample address");
  assert.match(modal, /<KaspaQrCard[\s\S]*?mode="single"[\s\S]*?address=\{sampleAddress\}/, "single output preview reuses the Phase 1 QR card with the plain address fallback");
  assert.match(modal, /kusdtQrMode === "plain" \? plainPreviewAddress : previewUri/, "kUSDT preview keeps a plain address QR fallback");
  assert.match(modal, /buildKaspaQrUri\(\{ address: sampleAddress, amountSompi: previewSompi/, "non kUSDT URI is the canonical KAS amount URI");
});

test("checkout preview: modal copy has no swap or fiat partner names, no dashes, and no version labels", () => {
  const modal = src(PREVIEW_MODAL);
  assert.ok(!/change[\s_-]?now|changelly|moonpay|transak|ramp network|simplex|banxa|mercuryo/i.test(modal), "no partner names");
  assert.ok(!/[\u2014\u2013]/.test(modal), "no em or en dashes");
  assert.ok(!/\bV2\b/i.test(modal), "no version labels");
  // Prose hyphens: drop imports, class lists and data/test attributes, then scan remaining strings and JSX text.
  const copySource = modal
    .replace(/^import .*$/gm, "")
    .replace(/className=(?:"[^"]*"|\{[\s\S]*?\n\s*\})/g, "")
    .replace(/\b(testId|href|id)=("[^"]*"|\{[^}]*\})/g, "")
    .replace(/className = "[^"]*"/g, "")
    .replace(/asset=kusdt-tn10/g, "");
  const literals = [...copySource.matchAll(/"([^"\n]*)"|'([^'\n]*)'|`([^`]*)`/g)]
    .map((m) => (m[1] ?? m[2] ?? m[3]).replace(/\$\{[^}]*\}/g, ""));
  assert.deepEqual(literals.filter((s) => /[A-Za-z]-[A-Za-z]/.test(s)), [], "no prose hyphens in modal copy");
  const jsxText = [...copySource.matchAll(/>([^<>{}]*[A-Za-z][^<>{}]*)</g)].map((m) => m[1]);
  assert.deepEqual(jsxText.filter((s) => /[A-Za-z]-[A-Za-z]/.test(s)), [], "no prose hyphens in JSX text");
});

// ---------------------------------------------------------------- docs and BFF honesty fixes

test("docs honesty: kaspa L1 docs and llms.txt use the live Mainnet sample address and transaction", async () => {
  const docs = src("app/docs/kaspa-l1/page.tsx");
  assert.ok(docs.includes("kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5"), "Mainnet kaspa-utxos sample address");
  assert.ok(docs.includes("1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"), "Mainnet kaspa-tx-decode sample txid");
  assert.ok(!docs.includes("kaspa:qz0s7v8x9y2m3n4p5q6r7s8t9u0v1w2x3y4z5a6b7c8d9e0f1g2h3j4k5l"), "placeholder Mainnet address removed");
  const { llmsTxt } = await import("./seo.ts");
  const mainnet = llmsTxt(false);
  assert.ok(mainnet.includes("/p/kaspa-utxos?address=kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5&limit=100"));
  assert.ok(mainnet.includes("/p/kaspa-tx-decode?tx_id=1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"));
  assert.ok(!mainnet.includes("https://gw.kasgate.app/p/kcc20-decode"), "kcc20 decode stays Testnet 10 only");
});

test("docs honesty: covenants and channels say Testnet 10, and no apps/web source links gw-kasgate.dagvault.io", async () => {
  const cov = src("app/docs/covenants/page.tsx");
  assert.ok(!/Mainnet Beta/.test(cov), "covenants docs drop the Mainnet Beta claim");
  assert.ok(cov.includes("Testnet 10 only until Mainnet covenant activation"), "covenants docs state Testnet 10 only");
  assert.ok(cov.includes('const GATEWAY = "https://gw-testnet.kasgate.app"'), "covenant curl examples target the Testnet 10 gateway");
  const ch = src("app/docs/channels/page.tsx");
  assert.ok(ch.includes("Payment channels are live on Kaspa Testnet 10"), "channels docs state Testnet 10 availability");
  assert.ok(ch.includes("Mainnet payment channels remain gated"), "channels docs state Mainnet gating");
  assert.ok(ch.includes("https://gw-testnet.kasgate.app/v1/channels/params?slug=kaspa-network"), "channels docs point to the Testnet 10 params URL");
  assert.ok(!ch.includes("Payment channels run on Kaspa mainnet"), "channels docs no longer claim Mainnet channels");
  const rep = src("app/docs/reputation/page.tsx");
  assert.ok(rep.includes('IS_TESTNET ? "https://gw-testnet.kasgate.app" : "https://gw.kasgate.app"'), "reputation snippets follow the network");
  const stale = [];
  const walk = (dir) => {
    for (const e of readdirSync(dir, { withFileTypes: true })) {
      const q = join(dir, e.name);
      if (e.isDirectory()) walk(q);
      else if (/\.(tsx?|txt|json)$/.test(e.name) && !e.name.endsWith(".test.mjs") && readFileSync(q, "utf8").includes("gw-kasgate.dagvault.io")) stale.push(q);
    }
  };
  for (const d of ["app", "components", "lib"]) walk(new URL("../" + d + "/", import.meta.url).pathname);
  assert.deepEqual(stale, [], "no stale dagvault gateway URLs in apps/web");
  for (const file of ["app/docs/covenants/page.tsx", "app/docs/channels/page.tsx", "app/docs/reputation/page.tsx", "app/docs/directory/page.tsx", "app/docs/kaspa-l1/page.tsx"]) {
    assert.ok(!/[\u2014\u2013]/.test(src(file)), file + " has no em or en dashes");
  }
});

test("signup redirect: /signup redirects to /onboarding", () => {
  const page = src("app/signup/page.tsx");
  assert.ok(page.includes('import { redirect } from "next/navigation"'));
  assert.ok(page.includes('redirect("/onboarding")'));
});

// ---------------------------------------------------------------- checkout preview: fiat first sheet (matches Phase 1 checkout)

test("checkout preview fiat first: merchant, countdown, USD total lead and exact KAS follows", () => {
  const modal = src(PREVIEW_MODAL);
  const hero = modal.indexOf("data-preview-fiat-hero");
  const grid = modal.indexOf("md:grid-cols-2");
  assert.ok(hero > 0 && hero < grid, "fiat first hero renders above the preview columns");
  const merchant = modal.indexOf("data-preview-hero-merchant");
  const countdown = modal.indexOf("data-preview-hero-countdown");
  const badge = modal.indexOf("data-preview-only-badge");
  const usd = modal.indexOf("data-preview-fiat-total");
  const kas = modal.indexOf("data-preview-kas-secondary");
  assert.ok(merchant > hero && countdown > merchant, "sample merchant name and countdown pill sit at the top of the hero");
  assert.ok(badge > countdown && usd > badge && kas > usd, "preview badge, USD total, then exact KAS amount");
  assert.match(modal, /const SAMPLE_MERCHANT_NAME = "Sample Coffee Shop"/);
  assert.match(modal, /const PREVIEW_COUNTDOWN_SECONDS = 15 \* 60 - 1/, "sample countdown starts at 14:59");
  assert.match(modal, /\{formatCountdown\(secondsLeft\)\}/, "countdown uses the shared mm:ss formatter");
  assert.match(modal, /const usdTotal = previewFormatted\.fiat/, "USD total uses the shared fiat and KAS formatter");
  assert.match(modal, /\{usdTotal\}/);
  assert.match(modal, /data-preview-kas-secondary=""[\s\S]{0,200}\{kasAmount\} KAS/, "exact KAS amount is secondary under the USD total");
  assert.ok(modal.includes("Preview only: sample checkout, no real funds move"), "unmistakable preview only badge");
  assert.match(modal, /Preview only\. No real funds move here\./, "existing preview only header copy stays");
  assert.ok(modal.includes("Preview only: this sample address cannot receive funds."), "QR area keeps preview only labeling");
});

test("checkout preview fiat first: Payment details is collapsed by default and lists sompi, rate, rail, and outputs", () => {
  const modal = src(PREVIEW_MODAL);
  assert.match(modal, /const \[paymentDetailsOpen, setPaymentDetailsOpen\] = useState\(false\)/, "collapsed by default");
  assert.match(modal, /aria-expanded=\{paymentDetailsOpen\}/);
  assert.match(modal, /aria-controls=\{paymentDetailsId\}/);
  assert.match(modal, /\{paymentDetailsOpen \? \(/, "panel renders only when expanded");
  assert.ok(modal.includes("<span>Payment details</span>"));
  for (const label of ["Exact sompi", "Locked rate", "Settlement rail", "Outputs and fee"]) {
    assert.ok(modal.includes("<span>" + label + "</span>"), label + " row");
  }
  assert.ok(modal.includes("Single output straight to merchant address"));
  assert.ok(modal.includes("Single output to conversion deposit (0% on chain fee)"));
  assert.match(modal, /setPaymentDetailsOpen\(false\);/, "reopening the preview collapses Payment details again");
});

test("checkout preview fiat first: amount wallet CTA and plain address QR fallback reuse the Phase 1 QR card", () => {
  const modal = src(PREVIEW_MODAL);
  const card = src("components/kaspa-qr-card.tsx");
  assert.match(modal, /import \{ KaspaQrCard \} from "\.\/kaspa-qr-card"/);
  assert.match(modal, /<KaspaQrCard\s+mode="single"/);
  assert.match(modal, /hideSompiInline/, "sompi stays inside Payment details");
  assert.ok(card.includes("Open in Kaspa wallet"));
  assert.ok(card.includes("Amount QR") && card.includes("Plain address QR"));
  assert.ok(card.includes("Wallet rejects amount links? Scan the plain address QR or copy address and exact KAS below."));
  assert.ok(modal.includes("Wallet rejects amount links? Scan the plain address QR or copy address and exact KAS below."));
  assert.match(modal, /import \{ buildKaspaQrUri, buildPlainKaspaQrAddress \} from "@\/lib\/kaspa-qr"/);
});

test("checkout preview fiat first: canonical URIs never double prefix on Mainnet or Testnet 10", async () => {
  const { buildKaspaQrUri, buildPlainKaspaQrAddress } = await import("./kaspa-qr.ts");
  const { kasDecimalToSompi } = await import("./kaspa-uri.ts");
  const { formatKasAmountForUri } = await import("./kas-usd-price.ts");
  const modal = src(PREVIEW_MODAL);
  const main = modal.match(/const SAMPLE_MAINNET_ADDRESS = "([^"]+)"/)[1];
  const tn = modal.match(/const SAMPLE_TESTNET_ADDRESS = "([^"]+)"/)[1];
  for (const [address, network, hrp] of [
    [main, "kaspa:mainnet", "kaspa:"],
    [tn, "kaspa:testnet-10", "kaspatest:"],
  ]) {
    for (const usd of [12, 49, 199]) {
      const sompi = kasDecimalToSompi(formatKasAmountForUri(usd, 0.1));
      const uri = buildKaspaQrUri({ address, amountSompi: sompi, network, outputCount: 1 });
      assert.ok(uri.startsWith(hrp), uri);
      assert.ok(!/(kaspa|kaspatest):(kaspa|kaspatest):/.test(uri), "double prefix in " + uri);
      assert.equal(uri.split(":").length, 2, "exactly one HRP separator in " + uri);
      assert.match(uri, /\?amount=\d+(\.\d{1,8})?$/);
      assert.ok(!uri.includes(","));
      const plain = buildPlainKaspaQrAddress({ address, network, outputCount: 1 });
      assert.equal(plain, address);
      assert.ok(!plain.includes("?"));
    }
    // Already prefixed input stays single prefixed; a foreign prefix is refused.
    assert.throws(() => buildKaspaQrUri({ address: hrp + address, amountSompi: 1n, network, outputCount: 1 }));
  }
  assert.equal(
    buildKaspaQrUri({ address: main, amountSompi: kasDecimalToSompi(formatKasAmountForUri(199, 0.025)), network: "kaspa:mainnet" }),
    main + "?amount=7960",
  );
});

test("checkout preview fiat first: optional Don't have KAS yet guide mirrors the live checkout", () => {
  const modal = src(PREVIEW_MODAL);
  assert.match(modal, /const \[buyKasGuideOpen, setBuyKasGuideOpen\] = useState\(false\)/, "guide collapsed by default");
  assert.match(modal, /aria-expanded=\{buyKasGuideOpen\}/);
  assert.ok(modal.includes("Don&apos;t have KAS yet?"));
  assert.match(modal, /\{!isKusdt \? \(\s*<div className="rounded-xl border border-zinc-800 bg-zinc-950\/60" data-preview-buy-kas=""/, "guide hidden for the Testnet 10 kUSDT preview");
  assert.ok(modal.includes("Buy KAS with card through our non custodial fiat on ramp partner in a new tab."));
  assert.ok(modal.includes("label=\"Copy payment address\""));
  assert.ok(modal.includes("label=\"Copy exact KAS amount\""));
  assert.match(modal, /<CopyButton value=\{kasAmountForUri\} label="Copy exact KAS amount"/, "copied KAS amount is the ungrouped exact amount");
  assert.match(modal, /buyKasEnabled = false/, "optional prop defaults to the safe preview state");
  assert.match(modal, /const buyKasHref = buildBuyKasWithCardHref\(selectedItem\.usd\.toFixed\(2\)\)/);
  assert.match(modal, /href=\{buyKasHref\}\s+target="_blank"\s+rel="noopener noreferrer"/);
  assert.match(modal, /data-preview-buy-kas-state="preview"/, "preview only action when card purchases are not enabled");
  assert.ok(!/fetch\(|method:\s*"POST"|\/api\/pay/.test(modal), "preview performs no writes");
});

test("checkout preview fiat first: buy KAS href carries only a validated amount", async () => {
  const { buildBuyKasWithCardHref } = await import("./pay-phase-c.ts");
  assert.equal(buildBuyKasWithCardHref("12.00"), "/go/buy-kas?amount=12.00");
  assert.equal(buildBuyKasWithCardHref("199.00"), "/go/buy-kas?amount=199.00");
  assert.equal(buildBuyKasWithCardHref("0.50"), "/go/buy-kas");
});

test("checkout preview fiat first: kUSDT remains Testnet 10 only and new copy stays clean", () => {
  const modal = src(PREVIEW_MODAL);
  assert.match(modal, /rail === "kusdt" && !IS_TESTNET \? "kas" : rail/);
  assert.match(modal, /PREVIEW_RAILS\.filter\(\(option\) => IS_TESTNET \|\| !option\.testnetOnly\)/);
  assert.ok(!/change[\s_-]?now|changelly|moonpay|transak|ramp network|simplex|banxa|mercuryo/i.test(modal), "no partner names");
  assert.ok(!/[\u2014\u2013]/.test(modal), "no em or en dashes");
  assert.ok(!/\bBeta\b|\bV2\b/.test(modal), "no Beta or version labels");
});

test("?tab=developers opens the Developers tab and existing ?tab= aliases keep their tab and section", () => {
  assert.deepEqual(resolveDashboardTabForQuery("developers"), { tab: "developers", sectionId: null });
  assert.deepEqual(resolveDashboardTabForQuery("agent-budgets"), { tab: "developers", sectionId: "dash-agent-budgets" });
  assert.deepEqual(resolveDashboardTabForQuery("l1-webhooks"), { tab: "developers", sectionId: "dash-l1-webhooks" });
  assert.deepEqual(resolveDashboardTabForQuery("showcase"), { tab: "store", sectionId: "dash-showcase" });
  assert.equal(resolveDashboardTabForQuery(null), null);
  assert.equal(resolveDashboardTabForQuery(""), null);
  assert.equal(resolveDashboardTabForQuery("unknown"), null);

  const client = src("components/dashboard-client.tsx");
  assert.match(client, /resolveDashboardTabForQuery\(new URLSearchParams\(window\.location\.search\)\.get\("tab"\)\)/);
  assert.match(client, /setActiveTab\(resolved\.tab\)/);
});

test("footer support email is wrapped in email_off comments so served HTML matches hydration", () => {
  const chrome = src("components/site-chrome.tsx");
  assert.match(chrome, /<!--email_off--><a href="mailto:/);
  assert.match(chrome, /<\/a><!--\/email_off-->/);
});
