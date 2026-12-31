import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { fromPayOrder, normalizeBuyerTaxReceipt, withPublicReceiptItemNames } from "./buyer-receipt.ts";
import { buildRefundBasisUpdate, readRefundBasisDefault } from "./types.ts";

const SESSION = "pay_" + "a".repeat(32);
const KAS_TX = "1".repeat(64);
const REFUND_TX = "2".repeat(64);
const BASE_TX = "0x" + "3".repeat(64);

const baseReceipt = {
  session_id: SESSION,
  network: "kaspa:mainnet",
  status: "settled",
  merchant_name: "Demo Store",
  amount_usd: "10.00",
  kas_amount: "100.00000000",
  gross_sompi: 10000000000,
  settlement_asset: "KAS",
  settlement_chain: "kaspa",
  kaspa_input_tx: { txid: KAS_TX, explorer_url: null },
  payout_tx: null,
  line_items: [],
  signed_receipt: { signed: false },
};

function render(components) {
  const code = [
    'import fs from "node:fs";',
    'import { createElement } from "react";',
    'import { createRequire } from "node:module";',
    'const req = createRequire(process.cwd() + "/package.json");',
    'const server = req("react-dom/server");',
    'globalThis.React = req("react");',
    'const receiptMod = await import("./components/buyer-tax-receipt.tsx");',
    'const Receipt = receiptMod.BuyerTaxReceipt ?? receiptMod.default?.BuyerTaxReceipt;',
    'const basisMod = await import("./components/refund-basis-settings.tsx");',
    'const Basis = basisMod.RefundBasisSettings ?? basisMod.default?.RefundBasisSettings;',
    'const items = JSON.parse(fs.readFileSync(0, "utf8"));',
    'console.log(JSON.stringify(items.map((item) => item.kind === "basis"',
    '  ? server.renderToStaticMarkup(createElement(Basis, { merchant: item.merchant, onSaved() {}, onUnauthorized() {} }))',
    '  : server.renderToStaticMarkup(createElement(Receipt, { receipt: item.receipt, isDedicatedPage: true })))));',
  ].join("\n");
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  const out = spawnSync(path.resolve("node_modules/.bin/tsx"), ["--input-type=module", "-e", code], {
    cwd: process.cwd(),
    env,
    encoding: "utf8",
    input: JSON.stringify(components),
  });
  assert.equal(out.status, 0, out.stderr);
  return JSON.parse(out.stdout);
}

test("buyer receipt shows no refund section when there is no refund", () => {
  const plain = normalizeBuyerTaxReceipt(baseReceipt);
  assert.equal(plain.refund_summary, null);
  const none = normalizeBuyerTaxReceipt({ ...baseReceipt, refund_status: "none", refunds: [] });
  assert.equal(none.refund_summary, null);
  const pendingOnly = normalizeBuyerTaxReceipt({
    ...baseReceipt,
    refunds: [{ status: "awaiting_payout", asset: "KAS", refund_sompi: 500000000, tx_hash: null }],
  });
  assert.equal(pendingOnly.refund_summary, null);
  for (const html of render([plain, none, pendingOnly].map((receipt) => ({ receipt })))) {
    assert.ok(!html.includes('data-testid="receipt-refunds"'));
    assert.ok(!html.includes("Partially refunded"));
  }
});

test("buyer receipt shows a full refund with the KAS amount and linked refund txid", () => {
  const receipt = normalizeBuyerTaxReceipt({
    ...baseReceipt,
    refund_status: "full",
    refunds: [{ status: "completed", asset: "KAS", amount_base_units: "10000000000", txid: REFUND_TX, completed_at: "2026-12-30T10:00:00Z" }],
  });
  assert.equal(receipt.refund_summary.status, "full");
  assert.equal(receipt.refund_summary.refunds[0].amount_display, "100.00000000 KAS");
  assert.equal(receipt.refund_summary.refunds[0].explorer_url, "https://explorer.kaspa.org/txs/" + REFUND_TX);
  const [html] = render([{ receipt }]);
  assert.match(html, /data-refund-status="full"/);
  assert.match(html, /data-testid="receipt-refund-status"[^>]*>Refunded</);
  assert.ok(html.includes("100.00000000 KAS"));
  assert.ok(html.includes('href="https://explorer.kaspa.org/txs/' + REFUND_TX + '"'));
  assert.ok(html.includes(REFUND_TX));
});

test("buyer receipt shows a partial refund and infers the status from merchant refund fields", () => {
  const declared = normalizeBuyerTaxReceipt({
    ...baseReceipt,
    refund_status: "partial",
    refunds: [{ status: "completed", asset: "KAS", amount_base_units: 150000001, txid: REFUND_TX }],
  });
  assert.equal(declared.refund_summary.status, "partial");
  const [html] = render([{ receipt: declared }]);
  assert.match(html, /data-testid="receipt-refund-status"[^>]*>Partially refunded</);
  assert.ok(html.includes("1.50000001 KAS"));

  const order = fromPayOrder({
    session_id: SESSION,
    reconciliation_status: "reconciled",
    amount_usd: "10.00",
    kas_amount: "100.00000000",
    gross_sompi: 10000000000,
    settlement_asset: "KAS",
    kas_tx_id: KAS_TX,
    refunds: [
      { refund_id: "rfd_1", status: "completed", asset: "KAS", chain: "kaspa", refund_sompi: 2500000000, refund_kas: "25.00000000", tx_hash: REFUND_TX },
      { refund_id: "rfd_2", status: "awaiting_payout", asset: "KAS", refund_sompi: 1, tx_hash: null },
    ],
  });
  assert.equal(order.refund_summary.status, "partial");
  assert.equal(order.refund_summary.refunds.length, 1);
  assert.equal(order.refund_summary.totals[0].amount_display, "25.00000000 KAS");

  const fullOrder = fromPayOrder({
    session_id: SESSION,
    reconciliation_status: "reconciled",
    kas_amount: "100.00000000",
    gross_sompi: 10000000000,
    settlement_asset: "KAS",
    refunds: [
      { refund_id: "rfd_1", status: "completed", asset: "KAS", refund_sompi: 4000000000, tx_hash: REFUND_TX },
      { refund_id: "rfd_2", status: "completed", asset: "KAS", refund_kas: "60", tx_hash: "4".repeat(64) },
    ],
  });
  assert.equal(fullOrder.refund_summary.status, "full");
  assert.equal(fullOrder.refund_summary.totals[0].amount_display, "100.00000000 KAS");
});

test("refund amounts use the refunded asset decimals: KAS 8, USDC and USDT 6", () => {
  const receipt = normalizeBuyerTaxReceipt({
    ...baseReceipt,
    network: "kaspa:testnet-10",
    refund_status: "partial",
    refunds: [
      { status: "completed", asset: "KAS", amount_base_units: "123456789" },
      { status: "completed", asset: "USDC", chain: "base", amount_base_units: "2500000", txid: BASE_TX },
      { status: "completed", asset: "USDT", chain: "bnb", refund_asset_amount: "1234.5", txid: BASE_TX },
      { status: "completed", asset: "USDC", chain: "base", refund_usd: "0.123456" },
    ],
  });
  assert.deepEqual(
    receipt.refund_summary.refunds.map((refund) => refund.amount_display),
    ["1.23456789 KAS", "2.500000 USDC", "1,234.500000 USDT", "0.123456 USDC"],
  );
  assert.equal(receipt.refund_summary.refunds[1].explorer_url, "https://sepolia.basescan.org/tx/" + BASE_TX);
  assert.equal(receipt.refund_summary.refunds[2].explorer_url, "https://testnet.bscscan.com/tx/" + BASE_TX);
  const [html] = render([{ receipt }]);
  assert.ok(html.includes("1,234.500000 USDT"));
  assert.ok(html.includes("https://sepolia.basescan.org/tx/" + BASE_TX));
});

test("refund txid links reject unsafe explorer URLs and escape text", () => {
  const receipt = normalizeBuyerTaxReceipt({
    ...baseReceipt,
    refund_status: "partial",
    refunds: [{ status: "completed", asset: "KAS", amount_base_units: "1", txid: "<img src=x onerror=alert(1)>", explorer_url: "javascript:alert(1)" }],
  });
  assert.equal(receipt.refund_summary.refunds[0].explorer_url, null);
  const [html] = render([{ receipt }]);
  assert.ok(!html.includes("<img src=x"));
  assert.ok(!html.includes("javascript:alert"));
});

const merchant = { id: "m1", kaspa_address: null, display_name: "Demo Store", email: null, is_active: true, created_at: "2026-12-01T00:00:00Z", prepaid_expiry_days: null };

test("refund basis setting is hidden until the gateway returns refund_basis_default", () => {
  assert.equal(readRefundBasisDefault(merchant), null);
  assert.equal(readRefundBasisDefault({ ...merchant, refund_basis_default: undefined }), null);
  const [html] = render([{ kind: "basis", merchant }]);
  assert.equal(html, "");
});

test("refund basis setting renders both options with the saved one selected", () => {
  assert.equal(readRefundBasisDefault({ ...merchant, refund_basis_default: "kas_amount" }), "kas_amount");
  const [usd, kas] = render([
    { kind: "basis", merchant: { ...merchant, refund_basis_default: "usd_value" } },
    { kind: "basis", merchant: { ...merchant, refund_basis_default: "kas_amount" } },
  ]);
  assert.ok(usd.includes('data-testid="refund-basis-settings"'));
  assert.ok(usd.includes("Original USD value"));
  assert.ok(usd.includes("Original KAS amount"));
  assert.match(usd, /<input[^>]*checked=""[^>]*value="usd_value"/);
  assert.doesNotMatch(usd, /<input[^>]*checked=""[^>]*value="kas_amount"/);
  assert.match(kas, /<input[^>]*checked=""[^>]*value="kas_amount"/);
});

test("refund basis save payload carries only refund_basis_default", () => {
  assert.deepEqual(buildRefundBasisUpdate("usd_value"), { refund_basis_default: "usd_value" });
  assert.deepEqual(buildRefundBasisUpdate("kas_amount"), { refund_basis_default: "kas_amount" });
});

const merchantOrder = {
  session_id: SESSION,
  reconciliation_status: "reconciled",
  status: "settled",
  network: "kaspa:mainnet",
  amount_usd: "10.00",
  kas_amount: "100.00000000",
  gross_sompi: 10000000000,
  settlement_asset: "KAS",
  kas_tx_id: KAS_TX,
};

test("1 sompi short: public receipt and dashboard both use the gateway refund_status", () => {
  const publicRows = [{ status: "completed", asset: "KAS", amount_base_units: "9999999999", txid: REFUND_TX }];
  const dashboardRows = [{ refund_id: "rfd_1", status: "completed", asset: "KAS", refund_sompi: 9999999999, refund_kas: "99.99999999", refund_usd: "10.00", tx_hash: REFUND_TX }];
  for (const status of ["full", "partial"]) {
    assert.equal(normalizeBuyerTaxReceipt({ ...baseReceipt, refund_status: status, refunds: publicRows }).refund_summary.status, status);
    assert.equal(fromPayOrder({ ...merchantOrder, refund_status: status, refunds: dashboardRows }).refund_summary.status, status);
  }
  assert.equal(normalizeBuyerTaxReceipt({ ...baseReceipt, refund_status: "none", refunds: publicRows }).refund_summary, null);
  assert.equal(fromPayOrder({ ...merchantOrder, refund_status: "none", refunds: dashboardRows }).refund_summary, null);

  // Without refund_status, both use the same fallback, matching the gateway: the USD value covers the order.
  const noUsd = [{ ...dashboardRows[0], refund_usd: "9.99" }];
  assert.equal(normalizeBuyerTaxReceipt({ ...baseReceipt, refunds: publicRows }).refund_summary.status, "partial");
  assert.equal(fromPayOrder({ ...merchantOrder, refunds: noUsd }).refund_summary.status, "partial");
  assert.equal(fromPayOrder({ ...merchantOrder, refunds: dashboardRows }).refund_summary.status, "full");
  assert.equal(
    normalizeBuyerTaxReceipt({ ...baseReceipt, refunds: [{ ...publicRows[0], refund_usd: "10.00" }] }).refund_summary.status,
    "full",
  );
});

test("mixed asset refunds: public receipt and dashboard agree", async () => {
  const publicRows = [
    { status: "completed", asset: "KAS", amount_base_units: "6000000000", txid: REFUND_TX },
    { status: "completed", asset: "USDC", chain: "base", amount_base_units: "4000000", txid: BASE_TX },
  ];
  const dashboardRows = [
    { refund_id: "rfd_1", status: "completed", asset: "KAS", refund_sompi: 6000000000, refund_usd: "6.00", tx_hash: REFUND_TX },
    { refund_id: "rfd_2", status: "completed", asset: "USDC", chain: "base", refund_sompi: 4000000000, refund_usd: "4.00", tx_hash: BASE_TX },
  ];
  for (const status of ["full", "partial"]) {
    assert.equal(normalizeBuyerTaxReceipt({ ...baseReceipt, refund_status: status, refunds: publicRows }).refund_summary.status, status);
    assert.equal(fromPayOrder({ ...merchantOrder, refund_status: status, refunds: dashboardRows }).refund_summary.status, status);
  }

  const partialDashboard = [dashboardRows[0], { ...dashboardRows[1], refund_sompi: 1000000000, refund_usd: "1.00" }];
  const partialPublic = [publicRows[0], { ...publicRows[1], amount_base_units: "1000000" }];
  assert.equal(fromPayOrder({ ...merchantOrder, refunds: dashboardRows }).refund_summary.status, "full");
  assert.equal(fromPayOrder({ ...merchantOrder, refunds: partialDashboard }).refund_summary.status, "partial");
  assert.equal(normalizeBuyerTaxReceipt({ ...baseReceipt, refunds: partialPublic }).refund_summary.status, "partial");
  assert.equal(
    normalizeBuyerTaxReceipt({
      ...baseReceipt,
      refunds: [
        { ...publicRows[0], refund_usd: "6.00" },
        publicRows[1],
      ],
    }).refund_summary.status,
    "full",
  );

  // The dashboard order endpoint has no refund_status, so the dashboard copies it from the public receipt.
  const order = {
    ...merchantOrder,
    line_items: [{ name: "Demo coffee", quantity: 1, unit_price_usd: "10.00", total_usd: "10.00" }],
    receipt_proof: { signature: "sig" },
    refunds: partialDashboard,
  };
  let calls = 0;
  const fetcher = async () => {
    calls += 1;
    return new Response(JSON.stringify({ ...baseReceipt, refund_status: "full", refunds: publicRows }), { status: 200 });
  };
  const merged = await withPublicReceiptItemNames(order, fetcher);
  assert.equal(calls, 1);
  assert.equal(merged.refund_status, "full");
  assert.equal(fromPayOrder(merged).refund_summary.status, "full");

  // An order that already carries refund_status keeps it.
  const own = await withPublicReceiptItemNames({ ...order, refund_status: "partial" }, fetcher);
  assert.equal(own.refund_status, "partial");
  assert.equal(fromPayOrder(own).refund_summary.status, "partial");

  // A receipt for another session is not used.
  const warn = console.warn;
  console.warn = () => {};
  try {
    const mismatch = await withPublicReceiptItemNames(order, async () =>
      new Response(JSON.stringify({ ...baseReceipt, session_id: "pay_" + "b".repeat(32), refund_status: "full" }), { status: 200 }),
    );
    assert.equal(mismatch.refund_status, undefined);
  } finally {
    console.warn = warn;
  }
});

test("printed refund txid links are dark and underlined", async () => {
  const fsMod = await import("node:fs");
  const css = fsMod.readFileSync(new URL("../app/globals.css", import.meta.url), "utf8");
  const rule = /\.buyer-tax-receipt a\.receipt-refund-link,[^{]*\{([^}]*)\}/.exec(css);
  assert.ok(rule, "print rule for refund links");
  assert.match(rule[1], /color:\s*#000000 !important/);
  assert.match(rule[1], /text-decoration:\s*underline !important/);
  assert.ok(css.lastIndexOf("@media print", rule.index) >= 0);
  const receipt = normalizeBuyerTaxReceipt({
    ...baseReceipt,
    refund_status: "full",
    refunds: [{ status: "completed", asset: "KAS", amount_base_units: "10000000000", txid: REFUND_TX }],
  });
  const [html] = render([{ receipt }]);
  assert.match(html, /<a[^>]*class="receipt-refund-link [^"]*"[^>]*data-testid="receipt-refund-txid"/);
});
