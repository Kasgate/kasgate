import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { computeSalesSummary, formatKasSummary, sumConfirmedPayOrders } from "./dashboard-ux.ts";
import {
  buildBuyerTaxReceiptCsv,
  buildKaspaExplorerUrl,
  buildPayoutExplorerUrl,
  BUYER_RECEIPT_COPY,
  escapeCsvCell,
  formatReceiptNetwork,
  fromPayOrder,
  fromPaySession,
  isOrderSettled,
  isValidPaySessionId,
  normalizeBuyerTaxReceipt,
  RECEIPT_CSV_HEADERS,
  normalizeLineItems,
  safeExplorerUrl,
  safeGatewayPublicUrl,
  withPublicReceiptItemNames,
} from "./buyer-receipt.ts";

const VALID_SESSION_ID = "pay_" + "a1b2c3d4".repeat(4);
const VALID_KASPA_TXID = "ab".repeat(32);
const VALID_EVM_HASH = "0x" + "cd".repeat(32);
const VALID_SOL_SIG = "5J7H9k2mN8pQ3rS6tU9vW1xY4zA7bC2dE5fG8hJ1kL4mN7pQ";

test("isValidPaySessionId enforces strict pay_ + 32 lowercase hex", () => {
  assert.equal(isValidPaySessionId(VALID_SESSION_ID), true);
  assert.equal(isValidPaySessionId("pay_" + "A".repeat(32)), false);
  assert.equal(isValidPaySessionId("pay_" + "a".repeat(31)), false);
  assert.equal(isValidPaySessionId("pay_" + "a".repeat(33)), false);
  assert.equal(isValidPaySessionId("../pay_" + "a".repeat(32)), false);
  assert.equal(isValidPaySessionId("pay_../etc/passwd"), false);
  assert.equal(isValidPaySessionId(""), false);
  assert.equal(isValidPaySessionId(null), false);
});

test("safeExplorerUrl allows only trusted HTTPS blockchain explorers", () => {
  assert.equal(
    safeExplorerUrl("https://explorer.kaspa.org/txs/" + VALID_KASPA_TXID),
    "https://explorer.kaspa.org/txs/" + VALID_KASPA_TXID,
  );
  assert.equal(
    safeExplorerUrl("https://tn10.kaspa.stream/txs/" + VALID_KASPA_TXID),
    "https://tn10.kaspa.stream/txs/" + VALID_KASPA_TXID,
  );
  assert.equal(
    safeExplorerUrl("https://basescan.org/tx/" + VALID_EVM_HASH),
    "https://basescan.org/tx/" + VALID_EVM_HASH,
  );
  assert.equal(
    safeExplorerUrl("https://sepolia.basescan.org/tx/" + VALID_EVM_HASH),
    "https://sepolia.basescan.org/tx/" + VALID_EVM_HASH,
  );
  assert.equal(
    safeExplorerUrl("https://bscscan.com/tx/" + VALID_EVM_HASH),
    "https://bscscan.com/tx/" + VALID_EVM_HASH,
  );
  assert.equal(
    safeExplorerUrl("https://solscan.io/tx/" + VALID_SOL_SIG),
    "https://solscan.io/tx/" + VALID_SOL_SIG,
  );

  // Reject unsafe protocols, credentials, and unknown hosts
  assert.equal(safeExplorerUrl("javascript:alert(1)"), null);
  assert.equal(safeExplorerUrl("data:text/html,<script>alert(1)</script>"), null);
  assert.equal(safeExplorerUrl("http://explorer.kaspa.org/txs/" + VALID_KASPA_TXID), null);
  assert.equal(safeExplorerUrl("https://user:pass@explorer.kaspa.org/txs/" + VALID_KASPA_TXID), null);
  assert.equal(safeExplorerUrl("https://evil.example/tx/" + VALID_EVM_HASH), null);
  assert.equal(safeExplorerUrl("https://basescan.org.evil.com/tx/" + VALID_EVM_HASH), null);
  assert.equal(safeExplorerUrl(null), null);
});

test("safeGatewayPublicUrl allows gateway relative paths and same-origin URLs only", () => {
  const base = "https://api.kasgate.app";
  assert.equal(
    safeGatewayPublicUrl("/.well-known/kasgate-keys.json", base),
    "https://api.kasgate.app/.well-known/kasgate-keys.json",
  );
  assert.equal(
    safeGatewayPublicUrl("/v1/receipts/" + VALID_KASPA_TXID, base),
    "https://api.kasgate.app/v1/receipts/" + VALID_KASPA_TXID,
  );
  assert.equal(
    safeGatewayPublicUrl("https://api.kasgate.app/.well-known/kasgate-keys.json", base),
    "https://api.kasgate.app/.well-known/kasgate-keys.json",
  );
  assert.equal(safeGatewayPublicUrl("//evil.example/keys.json", base), null);
  assert.equal(safeGatewayPublicUrl("javascript:alert(1)", base), null);
  assert.equal(safeGatewayPublicUrl("https://evil.example/.well-known/kasgate-keys.json", base), null);
});

test("buildKaspaExplorerUrl and buildPayoutExplorerUrl produce valid explorer links", () => {
  assert.equal(
    buildKaspaExplorerUrl(VALID_KASPA_TXID, "kaspa:mainnet"),
    "https://explorer.kaspa.org/txs/" + VALID_KASPA_TXID,
  );
  assert.equal(
    buildKaspaExplorerUrl(VALID_KASPA_TXID, "kaspa:testnet-10"),
    "https://tn10.kaspa.stream/txs/" + VALID_KASPA_TXID,
  );
  assert.equal(buildKaspaExplorerUrl("not-hex", "kaspa:mainnet"), null);

  assert.equal(
    buildPayoutExplorerUrl(VALID_EVM_HASH, "base", "kaspa:mainnet"),
    "https://basescan.org/tx/" + VALID_EVM_HASH,
  );
  assert.equal(
    buildPayoutExplorerUrl(VALID_EVM_HASH, "base", "kaspa:testnet-10"),
    "https://sepolia.basescan.org/tx/" + VALID_EVM_HASH,
  );
  assert.equal(
    buildPayoutExplorerUrl(VALID_EVM_HASH, "bnb", "kaspa:mainnet"),
    "https://bscscan.com/tx/" + VALID_EVM_HASH,
  );
  assert.equal(
    buildPayoutExplorerUrl(VALID_SOL_SIG, "solana", "kaspa:mainnet"),
    "https://solscan.io/tx/" + VALID_SOL_SIG,
  );
  assert.equal(buildPayoutExplorerUrl("invalid", "base", "kaspa:mainnet"), null);
});

test("escapeCsvCell neutralizes spreadsheet formulas and applies RFC 4180 quoting", () => {
  assert.equal(escapeCsvCell("=SUM(A1:A2)"), "'=SUM(A1:A2)");
  assert.equal(escapeCsvCell("+1+2"), "'+1+2");
  assert.equal(escapeCsvCell("-10.00"), "'-10.00");
  assert.equal(escapeCsvCell("@HYPERLINK(1)"), "'@HYPERLINK(1)");
  assert.equal(escapeCsvCell("\tcmd"), "'\tcmd");
  assert.equal(escapeCsvCell("\rcmd"), '"\'\rcmd"');
  assert.equal(escapeCsvCell('Coffee, "Large"'), '"Coffee, ""Large"""');
  assert.equal(escapeCsvCell(null), "");
});

test("buildBuyerTaxReceiptCsv outputs formula-safe RFC 4180 CSV with CRLF", () => {
  const receipt = normalizeBuyerTaxReceipt(
    {
      session_id: VALID_SESSION_ID,
      order_id: "=ORD-99",
      invoice_id: "INV-100",
      receipt_id: "rcpt_001",
      network: "kaspa:testnet-10",
      status: "reconciled",
      merchant_name: 'Hanoi Roasters, "HQ"',
      created_at: "2026-12-23T10:00:00Z",
      settled_at: "2026-12-23T10:01:12Z",
      rate_locked_at: "2026-12-23T10:00:00Z",
      amount_usd: "42.50",
      kas_amount: "425.0000",
      gross_sompi: 42500000000,
      kas_usd_rate: "0.1000",
      platform_fee_kas: "4.2500",
      platform_fee_usd: "0.43",
      net_settlement_kas: "420.7500",
      net_settlement_usd: "42.07",
      settlement_asset: "USDC",
      settlement_chain: "base",
      rail: "usdc:base",
      line_items: [
        { name: "+Single Origin Beans", quantity: 2, unit_price_usd: "21.25", total_usd: "42.50", sku: "BEANS-01" },
      ],
      kaspa_input_tx: {
        txid: VALID_KASPA_TXID,
        explorer_url: "https://tn10.kaspa.stream/txs/" + VALID_KASPA_TXID,
      },
      payout_tx: {
        asset: "USDC",
        chain: "base",
        tx_hash: VALID_EVM_HASH,
        explorer_url: "https://sepolia.basescan.org/tx/" + VALID_EVM_HASH,
        status: "settled",
      },
      signed_receipt: {
        signed: true,
        receipt_id: "rcpt_001",
        key_id: "kg-key-2026",
        signature: "sig_abcdef1234567890",
        keys_url: "/.well-known/kasgate-keys.json",
        receipt_url: "/v1/receipts/" + VALID_KASPA_TXID,
        proof: { key_id: "kg-key-2026" },
      },
    },
    "https://testnet-api.kasgate.app",
  );
  assert.ok(receipt);
  const csv = buildBuyerTaxReceiptCsv(receipt);
  assert.ok(csv.includes("\r\n"));
  assert.ok(csv.includes("'=ORD-99"));
  assert.ok(csv.includes("'+Single Origin Beans"));
  assert.ok(csv.includes('"Hanoi Roasters, ""HQ"""'));
  assert.ok(csv.includes("https://testnet-api.kasgate.app/.well-known/kasgate-keys.json"));
});

test("normalizeLineItems handles explicit items and fallback total", () => {
  const explicit = normalizeLineItems(
    [{ name: "Espresso", quantity: 2, unit_price_usd: "4.50", total_usd: "9.00", sku: "ESP-1" }],
    "Fallback",
    "9.00",
  );
  assert.equal(explicit.length, 1);
  assert.equal(explicit[0].name, "Espresso");
  assert.equal(explicit[0].quantity, 2);

  const fallback = normalizeLineItems([], "Pro Plan", "29.00");
  assert.equal(fallback.length, 1);
  assert.equal(fallback[0].name, "Pro Plan");
  assert.equal(fallback[0].total_usd, "29.00");
});

test("fromPaySession and fromPayOrder normalize receipts and strictly gate signed proof", () => {
  const sessionReceipt = fromPaySession(
    {
      session_id: VALID_SESSION_ID,
      status: "settled",
      amount_usd: "15.00",
      kas_amount: "150.00",
      kas_usd_rate: "0.10",
      txid: VALID_KASPA_TXID,
      receipt: { key_id: "k1", signature: "sig1" },
    },
    { merchant_display_name: "Saigon Coffee", title: "Cold Brew", settlement_asset: "KAS" },
    "https://testnet-api.kasgate.app",
  );
  assert.equal(sessionReceipt.merchant_name, "Saigon Coffee");
  assert.equal(sessionReceipt.signed_receipt.signed, true);
  assert.equal(
    sessionReceipt.signed_receipt.receipt_url,
    "https://testnet-api.kasgate.app/v1/receipts/" + VALID_KASPA_TXID,
  );
  assert.equal(sessionReceipt.payout_tx, null);

  // PayOrder with itemized_receipt ONLY (no receipt_proof) must NOT emit signed receipt URL
  const unsignedOrder = fromPayOrder(
    {
      session_id: VALID_SESSION_ID,
      reconciliation_status: "kas_confirmed",
      order_id: "ORD-1",
      amount_usd: "12.00",
      kas_amount: "120.00",
      kas_tx_id: VALID_KASPA_TXID,
      itemized_receipt: { receipt_id: "itemized_only" },
    },
    "Saigon Coffee",
    "https://testnet-api.kasgate.app",
  );
  assert.equal(unsignedOrder.signed_receipt.signed, false);
  assert.equal(unsignedOrder.signed_receipt.receipt_url, null);
  assert.equal(isOrderSettled({ session_id: VALID_SESSION_ID, reconciliation_status: "pending" }), false);
  assert.equal(isOrderSettled({ session_id: VALID_SESSION_ID, reconciliation_status: "reconciled" }), true);
});

test("copy hygiene: zero em/en dashes, zero prose hyphens, zero partner names, zero v2 tags", () => {
  const forbiddenPartners = /changenow|changelly|topper|guardarian|simpleswap|moonpay|transak/i;
  const forbiddenVersion = /\bv2\b/i;

  for (const [key, value] of Object.entries(BUYER_RECEIPT_COPY)) {
    assert.equal(value.includes("\u2014"), false, key + " must not contain em dash");
    assert.equal(value.includes("\u2013"), false, key + " must not contain en dash");
    assert.equal(value.includes("-"), false, key + " must not contain prose hyphen: " + value);
    assert.equal(forbiddenPartners.test(value), false, key + " must not name a partner");
    assert.equal(forbiddenVersion.test(value), false, key + " must not mention v2");
  }

  assert.equal(formatReceiptNetwork("kaspa:testnet-10"), "Kaspa Testnet 10");
  assert.equal(formatReceiptNetwork("kaspa:mainnet"), "Kaspa Mainnet");

  const uiFiles = [
    path.resolve("components/buyer-tax-receipt.tsx"),
    path.resolve("components/buyer-receipt-page-client.tsx"),
    path.resolve("app/pay/receipt/[sessionId]/page.tsx"),
  ];
  for (const file of uiFiles) {
    const src = fs.readFileSync(file, "utf8");
    assert.equal(src.includes("\u2014"), false, file + " must not contain em dash");
    assert.equal(src.includes("\u2013"), false, file + " must not contain en dash");
    assert.equal(forbiddenPartners.test(src), false, file + " must not name any partner");
  }
});

/** Minimal RFC 4180 parser for assertions. */
function parseCsv(text) {
  const rows = [];
  let row = [];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          cell += '"';
          i += 1;
        } else quoted = false;
      } else cell += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ",") {
      row.push(cell);
      cell = "";
    } else if (ch === "\r" && text[i + 1] === "\n") {
      row.push(cell);
      rows.push(row);
      row = [];
      cell = "";
      i += 1;
    } else cell += ch;
  }
  if (cell !== "" || row.length > 0) {
    row.push(cell);
    rows.push(row);
  }
  return rows;
}

const GATEWAY_CSV_COLUMNS = [
  "session_id",
  "order_id",
  "invoice_id",
  "receipt_id",
  "merchant_name",
  "network",
  "settled_at_utc",
  "item_name",
  "sku",
  "quantity",
  "unit_price_usd",
  "line_total_usd",
  "order_total_usd",
  "kas_amount",
  "locked_kas_usd_rate",
  "rate_locked_at_utc",
  "kaspa_input_txid",
  "kaspa_explorer_url",
  "payout_asset",
  "payout_chain",
  "payout_tx_hash",
  "payout_explorer_url",
  "bip340_key_id",
  "bip340_signature",
  "keys_verification_url",
];

test("buildBuyerTaxReceiptCsv matches the exact 25 column gateway schema, order, and row values", () => {
  assert.equal(GATEWAY_CSV_COLUMNS.length, 25);
  assert.deepEqual([...RECEIPT_CSV_HEADERS], GATEWAY_CSV_COLUMNS);
  const receipt = normalizeBuyerTaxReceipt(
    {
      session_id: VALID_SESSION_ID,
      order_id: "ORD-7",
      invoice_id: "INV-7",
      receipt_id: "rcpt_007",
      network: "kaspa:testnet-10",
      status: "settled",
      merchant_name: "Hanoi Roasters",
      created_at: "2026-12-23T10:00:00Z",
      settled_at: "2026-12-23T10:01:12Z",
      rate_locked_at: "2026-12-23T10:00:05Z",
      amount_usd: "42.50",
      kas_amount: "425.0000",
      kas_usd_rate: "0.1000",
      settlement_asset: "USDC",
      settlement_chain: "base",
      line_items: [
        { name: "Beans", quantity: 2, unit_price_usd: "19.50", total_usd: "39.00", sku: "BEANS-01" },
        { name: "Filters", quantity: 1, unit_price_usd: "3.50", total_usd: "3.50" },
      ],
      kaspa_input_tx: { txid: VALID_KASPA_TXID, explorer_url: "https://tn10.kaspa.stream/txs/" + VALID_KASPA_TXID },
      payout_tx: {
        asset: "USDC",
        chain: "base",
        tx_hash: VALID_EVM_HASH,
        explorer_url: "https://sepolia.basescan.org/tx/" + VALID_EVM_HASH,
        status: "settled",
      },
      signed_receipt: {
        signed: true,
        key_id: "kg-key-2026",
        signature: "sig_abcdef",
        keys_url: "/.well-known/kasgate-keys.json",
        proof: { key_id: "kg-key-2026" },
      },
    },
    "https://testnet-api.kasgate.app",
  );
  assert.ok(receipt);
  const rows = parseCsv(buildBuyerTaxReceiptCsv(receipt));
  assert.equal(rows.length, 3);
  assert.deepEqual(rows[0], GATEWAY_CSV_COLUMNS);
  assert.equal(rows[1].length, 25);
  assert.deepEqual(rows[1], [
    VALID_SESSION_ID,
    "ORD-7",
    "INV-7",
    "rcpt_007",
    "Hanoi Roasters",
    "kaspa:testnet-10",
    "2026-12-23T10:01:12Z",
    "Beans",
    "BEANS-01",
    "2",
    "19.50",
    "39.00",
    "42.50",
    "425.00000000",
    "0.1000",
    "2026-12-23T10:00:05Z",
    VALID_KASPA_TXID,
    "https://tn10.kaspa.stream/txs/" + VALID_KASPA_TXID,
    "USDC",
    "base",
    VALID_EVM_HASH,
    "https://sepolia.basescan.org/tx/" + VALID_EVM_HASH,
    "kg-key-2026",
    "sig_abcdef",
    "https://testnet-api.kasgate.app/.well-known/kasgate-keys.json",
  ]);
  assert.equal(rows[2][7], "Filters");
  assert.equal(rows[2][8], "");
  assert.equal(rows[2][12], "42.50");

  // Direct Kaspa settlement and unsigned receipt: payout and signature columns stay empty.
  const direct = fromPaySession(
    { session_id: VALID_SESSION_ID, status: "settled", amount_usd: "15.00", kas_amount: "150.00", kas_usd_rate: "0.10", txid: VALID_KASPA_TXID },
    { merchant_display_name: "Saigon Coffee", title: "Cold Brew", settlement_asset: "KAS" },
    "https://testnet-api.kasgate.app",
  );
  const directRows = parseCsv(buildBuyerTaxReceiptCsv(direct));
  assert.deepEqual(directRows[0], GATEWAY_CSV_COLUMNS);
  assert.deepEqual(directRows[1].slice(18, 25), ["", "", "", "", "", "", "https://testnet-api.kasgate.app/.well-known/kasgate-keys.json"]);
});

test("escapeCsvCell neutralizes formulas hidden behind leading whitespace or invisible characters", () => {
  assert.equal(escapeCsvCell("\u200B=CMD()"), "'\u200B=CMD()");
  assert.equal(escapeCsvCell("\uFEFF+1"), "'\uFEFF+1");
  assert.equal(escapeCsvCell("  \t@SUM(A1)"), "'  \t@SUM(A1)");
  assert.equal(escapeCsvCell("\u2060-1"), "'\u2060-1");
  assert.equal(escapeCsvCell("\u180E=1+1"), "'\u180E=1+1");
  assert.equal(escapeCsvCell("\u0000@cmd"), "'\u0000@cmd");
  assert.equal(escapeCsvCell("\u00A0 =HYPERLINK(1)"), "'\u00A0 =HYPERLINK(1)");
  assert.equal(escapeCsvCell("  normal text"), "  normal text");
  assert.equal(escapeCsvCell("Sticker pack"), "Sticker pack");
});

import { formatKasAmount, normalizeBuyerTaxReceiptCsv as normalizeReceiptCsv } from "./buyer-receipt.ts";
import { exactKasToSompi, parseSompi, plainExactKas } from "./exact-kas.ts";
import {
  csvField as exportCsvField,
  attachPayOrderRefunds,
  PAY_ORDER_EXPORT_COLUMNS,
  PAY_ORDER_REFUND_EXPORT_COLUMNS,
  payOrderExportRows,
  payOrderExportRowsWithRefunds,
  toCsv,
} from "./csv-export.ts";
import { GET as getReceiptCsv } from "../app/api/pay/receipts/[sessionId]/csv/route.ts";
import { proxyPayOpsExport } from "./server/pay-ops-proxy.ts";
import { kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";

test("dashboard receipt uses the merchant display name and falls back only when no name exists", () => {
  const order = { session_id: VALID_SESSION_ID, reconciliation_status: "reconciled", kas_amount: "1" };
  const preview = fromPayOrder(order, "KasGate Demo Store");
  const publicReceipt = normalizeBuyerTaxReceipt({ session_id: VALID_SESSION_ID, merchant_name: "KasGate Demo Store" });
  assert.equal(preview.merchant_name, "KasGate Demo Store");
  assert.equal(preview.merchant_name, publicReceipt.merchant_name);
  assert.ok(buildBuyerTaxReceiptCsv(preview).includes("KasGate Demo Store"));

  assert.equal(fromPayOrder({ ...order, merchant_name: "Older name" }, "  KasGate Demo Store  ").merchant_name, "KasGate Demo Store");
  assert.equal(fromPayOrder({ ...order, merchant_name: "Order Store" }, "").merchant_name, "Order Store");
  assert.equal(fromPayOrder({ ...order, merchant_display_name: "Linked Store" }, null).merchant_name, "Linked Store");
  assert.equal(fromPayOrder(order).merchant_name, "KasGate Merchant");
  assert.equal(fromPayOrder({ ...order, merchant_name: "   " }, " ").merchant_name, "KasGate Merchant");
  assert.equal(fromPaySession({ session_id: VALID_SESSION_ID, merchant_display_name: "KasGate Demo Store" }).merchant_name, "KasGate Demo Store");

  const dashboard = fs.readFileSync(path.resolve("components/dashboard-client.tsx"), "utf8");
  const panel = fs.readFileSync(path.resolve("components/pay-ops-panel.tsx"), "utf8");
  assert.match(dashboard, /<PayOpsPanel[^>]*merchantName=\{merchant\.display_name\}/);
  assert.match(panel, /fromPayOrder\(detail, merchantName\)/);
});

test("receipt KAS amounts are exact eight decimal values derived from sompi", async () => {
  const cases = [
    ["1", "0.00000001", "0.00000001"],
    ["0", "0.00000000", "0.00000000"],
    ["150000000", "1.50000000", "1.50000000"],
    ["125000000000", "1,250.00000000", "1250.00000000"],
    ["123456789012345678901", "1,234,567,890,123.45678901", "1234567890123.45678901"],
    ["99999999999999999999", "999,999,999,999.99999999", "999999999999.99999999"],
  ];
  for (const [sompi, display, plain] of cases) {
    assert.equal(formatKasAmount(null, sompi), display + " KAS");
    assert.equal(formatKasAmount(plain), display + " KAS");
    assert.equal(plainExactKas(BigInt(sompi)), plain);
    assert.equal(exactKasToSompi(plain), BigInt(sompi));

    const receipt = normalizeBuyerTaxReceipt({
      session_id: VALID_SESSION_ID,
      kas_amount: plain,
      gross_sompi: sompi,
      platform_fee_kas: "0",
      platform_fee_sompi: 0,
      net_settlement_kas: plain,
      net_settlement_sompi: sompi,
    });
    assert.ok(receipt);
    const rows = parseCsv(buildBuyerTaxReceiptCsv(receipt));
    assert.equal(rows[1][RECEIPT_CSV_HEADERS.indexOf("kas_amount")], plain);
  }

  // Integer sompi takes precedence over a less precise decimal display value.
  const preferred = normalizeBuyerTaxReceipt({ session_id: VALID_SESSION_ID, kas_amount: "1.23", gross_sompi: 123456789 });
  assert.equal(formatKasAmount(preferred.kas_amount, preferred.gross_sompi), "1.23456789 KAS");
  assert.equal(parseCsv(buildBuyerTaxReceiptCsv(preferred))[1][13], "1.23456789");
  assert.equal(formatKasAmount(0), "0.00000000 KAS");
  assert.equal(formatKasAmount(1e-8), "0.00000001 KAS");
  assert.equal(formatKasAmount("2.500000000"), "2.50000000 KAS");
  assert.equal(parseSompi(Number.MAX_SAFE_INTEGER + 1), null);
  for (const invalid of [null, undefined, "", ".", "abc", "Infinity", NaN, "0.000000001"]) {
    assert.equal(formatKasAmount(invalid), BUYER_RECEIPT_COPY.notAvailable);
  }

  const session = fromPaySession({ session_id: VALID_SESSION_ID, quoted_sompi: 1, platform_fee_sompi: 0, net_settlement_sompi: 1 });
  assert.equal(formatKasAmount(session.kas_amount, session.gross_sompi), "0.00000001 KAS");
  const order = fromPayOrder({ session_id: VALID_SESSION_ID, reconciliation_status: "reconciled", gross_sompi: 0, platform_fee_sompi: 0, net_settlement_sompi: 0 });
  assert.equal(order.platform_fee_sompi, 0);
  assert.equal(order.net_settlement_sompi, 0);

  const unified = fs.readFileSync(path.resolve("components/buyer-tax-receipt.tsx"), "utf8");
  assert.match(unified, /formatKasAmount\(receipt\.kas_amount, receipt\.gross_sompi\)/);
  assert.match(unified, /formatKasAmount\(receipt\.platform_fee_kas, receipt\.platform_fee_sompi\)/);
  assert.match(unified, /formatKasAmount\(receipt\.net_settlement_kas, receipt\.net_settlement_sompi\)/);
  const itemized = fs.readFileSync(path.resolve("components/itemized-receipt.tsx"), "utf8");
  for (const field of ["kas_amount", "platform_fee_kas", "net_settlement_kas"]) {
    assert.ok(itemized.includes("formatKasAmount(receipt." + field + ","));
  }

  const vm = await import("node:vm");
  const source = kasgatePayAutoJs("kaspa:testnet-10");
  const start = source.indexOf("function receiptKas(");
  const end = source.indexOf("function showItemized(", start);
  assert.ok(start >= 0 && end > start);
  const widgetFormat = vm.runInNewContext(source.slice(start, end) + "; receiptKas");
  assert.equal(widgetFormat("0", null), "0.00000000 KAS");
  assert.equal(widgetFormat("", "1"), "0.00000001 KAS");
  assert.equal(widgetFormat("1250.5"), "1,250.50000000 KAS");
});

test("receipt CSV route formats kas_amount exactly and preserves all other cells", async (t) => {
  const header = RECEIPT_CSV_HEADERS.join(",");
  const row = (name, amount) => {
    const cells = RECEIPT_CSV_HEADERS.map(() => "");
    cells[0] = VALID_SESSION_ID;
    cells[7] = name;
    cells[13] = amount;
    return cells.join(",");
  };
  const upstream =
    header + "\r\n" +
    [
      row('"Coffee, ""large""\r\nsecond line"', "0"),
      row("One sompi", "0.00000001"),
      row("Trailing", "1.50"),
      row("Large", '"1234567890123.45678901"'),
      row("Missing", ""),
    ].join("\r\n");
  const expected = upstream
    .replace(",0,", ",0.00000000,")
    .replace(",1.50,", ",1.50000000,")
    .replace('"1234567890123.45678901"', "1234567890123.45678901");

  assert.equal(normalizeReceiptCsv(upstream), expected);
  assert.equal(normalizeReceiptCsv("a,b\r\n1,2\r\n"), "a,b\r\n1,2\r\n");

  const original = globalThis.fetch;
  const originalEnv = process.env.GATEWAY_INTERNAL_URL;
  t.after(() => {
    globalThis.fetch = original;
    if (originalEnv === undefined) delete process.env.GATEWAY_INTERNAL_URL;
    else process.env.GATEWAY_INTERNAL_URL = originalEnv;
  });
  process.env.GATEWAY_INTERNAL_URL = "http://gateway.test";
  globalThis.fetch = async () =>
    new Response(upstream, {
      status: 200,
      headers: {
        "Content-Type": "text/csv",
        "Content-Disposition": 'attachment; filename="receipt.csv"',
      },
    });
  const response = await getReceiptCsv(new Request("http://web.test/api"), {
    params: Promise.resolve({ sessionId: VALID_SESSION_ID }),
  });
  assert.equal(response.status, 200);
  assert.equal(await response.text(), expected);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("content-disposition"), 'attachment; filename="receipt.csv"');

  globalThis.fetch = async () => new Response(JSON.stringify({ error: "receipt_not_found" }), { status: 404 });
  const missing = await getReceiptCsv(new Request("http://web.test/api"), {
    params: Promise.resolve({ sessionId: VALID_SESSION_ID }),
  });
  assert.equal(missing.status, 404);
});

test("web Pay tax export adds one row per completed refund and keeps every existing column", async () => {
  const tx1 = "11".repeat(32);
  const tx2 = "22".repeat(32);
  const order = {
    session_id: VALID_SESSION_ID,
    order_id: "ORD-REFUND",
    reconciliation_status: "reconciled",
    kas_amount: "2.00000000",
    refund_count: 2,
    refunded_sompi: 150000001,
    refunded_kas: "1.50000001",
    refunded_usd: "0.15",
  };
  const noRefund = { session_id: "pay_" + "b".repeat(32), order_id: "ORD-NONE", reconciliation_status: "reconciled", refund_count: 0 };
  const refunds = [
    { refund_id: "rfd_1", status: "completed", asset: "KAS", refund_sompi: 1, tx_hash: tx1, created_at: "2026-12-30T10:00:00Z", completed_at: "2026-12-30T10:01:00Z" },
    { refund_id: "rfd_2", status: "completed", asset: "KAS", refund_kas: "1.5", tx_hash: tx2, created_at: "2026-12-30T11:00:00Z", completed_at: "2026-12-30T11:01:00Z" },
    { refund_id: "rfd_3", status: "awaiting_payout", asset: "KAS", refund_sompi: 10, tx_hash: null },
  ];
  const range = { from: "2026-12-30", to: "2026-12-31" };
  const calls = [];
  const loaded = await attachPayOrderRefunds([order, noRefund], range, async (url) => {
    calls.push(String(url));
    return Response.json({ orders: [{ ...order, refunds }] });
  });
  assert.equal(calls.length, 1);
  assert.match(calls[0], /^\/api\/pay\/export\?format=json/);

  const rows = payOrderExportRowsWithRefunds(loaded);
  assert.deepEqual(rows.map((r) => r.row_type), ["order", "refund", "refund", "order"]);
  for (const [key, value] of Object.entries(payOrderExportRows([order])[0])) assert.equal(rows[0][key], value);
  assert.equal(rows[0].refunded_kas, "1.50000001");
  assert.deepEqual(
    rows.slice(1, 3).map((r) => [r.order_id, r.refund_txid, r.refund_kas, r.refund_date_utc]),
    [
      ["ORD-REFUND", tx1, "0.00000001", "2026-12-30T10:01:00Z"],
      ["ORD-REFUND", tx2, "1.50000000", "2026-12-30T11:01:00Z"],
    ],
  );
  assert.equal(rows[1].kas_amount, null);
  const csv = parseCsv(toCsv(PAY_ORDER_REFUND_EXPORT_COLUMNS, rows));
  assert.deepEqual(csv[0].slice(0, PAY_ORDER_EXPORT_COLUMNS.length), [...PAY_ORDER_EXPORT_COLUMNS]);
  assert.equal(csv[0][PAY_ORDER_EXPORT_COLUMNS.length], "row_type");
  const text = fs.readFileSync(path.resolve("components/tax-export.tsx"), "utf8");
  assert.match(text, /attachPayOrderRefunds\(page\.rows, range\)/);
  assert.match(text, /columns=\{PAY_ORDER_REFUND_EXPORT_COLUMNS\}/);

  let requested = 0;
  await attachPayOrderRefunds([noRefund], range, async () => {
    requested++;
    return Response.json({});
  });
  assert.equal(requested, 0);

  const fallback = await attachPayOrderRefunds([order], range, async (url) =>
    String(url).startsWith("/api/pay/export") ? Response.json({ orders: [], truncated: true }) : Response.json({ ...order, refunds }),
  );
  assert.equal(fallback[0].refunds.length, 3);

  await assert.rejects(
    attachPayOrderRefunds([order], range, async () => new Response("", { status: 502 })),
    /Refunds could not be loaded/,
  );
});

test("gateway Pay tax CSV proxy preserves appended refund columns and rows", async () => {
  const csv = [
    "session_id,order_id,refund_count,refunded_kas,row_type,refund_txid,refund_kas",
    [VALID_SESSION_ID, "ORD-1", "1", "0.00000001", "order", "", ""].join(","),
    [VALID_SESSION_ID, "ORD-1", "", "", "refund", "33".repeat(32), "0.00000001"].join(","),
    "",
  ].join("\r\n");
  const response = await proxyPayOpsExport("/v1/pay/export.csv", "csv", "tax.csv", {
    baseUrl: "http://gateway.test",
    fetchImpl: async () =>
      new Response(csv, { status: 200, headers: { "Content-Type": "text/csv", "X-KasGate-Export-Truncated": "false" } }),
  });
  assert.equal(response.status, 200);
  assert.equal(await response.text(), csv);
  assert.equal(response.headers.get("X-KasGate-Export-Truncated"), "false");
});

test("merchant name fallback applies only when every receipt source is missing or blank", () => {
  for (const missing of [null, undefined, "", "   ", "\t\n"]) {
    const payload = { session_id: VALID_SESSION_ID, merchant_name: missing, merchant_display_name: missing };
    assert.equal(normalizeBuyerTaxReceipt(payload).merchant_name, "KasGate Merchant");
    assert.equal(fromPaySession(payload, { merchant_display_name: missing }).merchant_name, "KasGate Merchant");
    assert.equal(fromPayOrder({ ...payload, reconciliation_status: "reconciled" }, missing).merchant_name, "KasGate Merchant");

    const named = { ...payload, display_name: "  KasGate Demo Store  " };
    assert.equal(normalizeBuyerTaxReceipt(named).merchant_name, "KasGate Demo Store");
    assert.equal(fromPaySession(named).merchant_name, "KasGate Demo Store");
    assert.equal(fromPayOrder({ ...named, reconciliation_status: "reconciled" }, missing).merchant_name, "KasGate Demo Store");
  }
});

test("dashboard refund CSV orders completed refunds after their own orders with blank sale amounts", () => {
  const order = (suffix, refunds) => ({
    session_id: "pay_" + suffix.repeat(32),
    order_id: "ORD-" + suffix,
    invoice_id: "INV-" + suffix,
    receipt_id: "rcpt-" + suffix,
    status: "settled",
    reconciliation_status: "reconciled",
    amount_usd: "10.00",
    gross_sompi: 10000000000,
    kas_amount: "100.00000000",
    kas_usd_rate: "0.1",
    platform_fee_kas: "0.20000000",
    net_settlement_kas: "99.80000000",
    refunded_usd: "1.00",
    refunded_kas: "10.00000000",
    refunds,
  });
  const refund = (id, status, sompi, extra = {}) => ({
    refund_id: id,
    status,
    asset: "KAS",
    refund_sompi: sompi,
    tx_hash: id + "-tx",
    created_at: "2026-12-30T09:00:00Z",
    completed_at: "2026-12-30T09:05:00Z",
    ...extra,
  });
  const first = order("a", [
    refund("a1", "completed", 0),
    refund("pending", "awaiting_payout", 500),
    refund("a2", "completed", "150000000", { refund_kas: "99" }),
  ]);
  const second = order("b", [
    refund("b1", "completed", 1),
    refund("b2", "completed", "123456789012345678901"),
    refund("cancelled", "cancelled", 1),
  ]);
  const third = order("c", [refund("pending-c", "awaiting_payout", 1)]);
  const csv = parseCsv(toCsv(PAY_ORDER_REFUND_EXPORT_COLUMNS, payOrderExportRowsWithRefunds([first, second, third])));
  const [headers, ...body] = csv;
  assert.deepEqual(headers, [
    ...PAY_ORDER_EXPORT_COLUMNS,
    "row_type", "refund_id", "refund_txid", "refund_kas", "refund_date_utc", "refund_asset", "refund_asset_amount",
    "refund_kas_usd_rate", "refund_usd_value",
    "filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund",
  ]);
  const records = body.map((cells) => Object.fromEntries(headers.map((h, i) => [h, cells[i]])));
  assert.deepEqual(
    records.map((r) => [r.row_type, r.order_id, r.refund_id]),
    [
      ["order", "ORD-a", ""],
      ["refund", "ORD-a", "a1"],
      ["refund", "ORD-a", "a2"],
      ["order", "ORD-b", ""],
      ["refund", "ORD-b", "b1"],
      ["refund", "ORD-b", "b2"],
      ["order", "ORD-c", ""],
    ],
  );
  for (const r of records) {
    if (r.row_type === "order") {
      assert.deepEqual([r.refund_id, r.refund_txid, r.refund_kas, r.refund_date_utc], ["", "", "", ""]);
      assert.equal(r.amount_usd, "10.00");
      assert.equal(r.refunded_kas, "10.00000000");
      continue;
    }
    const source = r.order_id === "ORD-a" ? first : second;
    assert.equal(r.session_id, source.session_id);
    assert.equal(r.invoice_id, source.invoice_id);
    assert.equal(r.refund_date_utc, "2026-12-30T09:05:00Z");
    for (const column of ["amount_usd", "kas_amount", "platform_fee_kas", "net_settlement_kas", "refunded_usd", "refunded_kas"]) {
      assert.equal(r[column], "", column);
    }
  }
  assert.deepEqual(
    records.filter((r) => r.row_type === "refund").map((r) => r.refund_kas),
    ["0.00000000", "1.50000000", "0.00000001", "1234567890123.45678901"],
  );
});

test("Orders, Bookkeeping and Period & tax CSVs append stored refund day rates", async () => {
  const exactRate = "0.12345678901234567890";
  const exactValue = "9007199254740993.123456";
  const refund = (id, extra = {}) => ({
    refund_id: id,
    status: "completed",
    asset: "KAS",
    refund_sompi: 100000000,
    completed_at: "2026-12-31T09:05:00Z",
    ...extra,
  });
  const order = {
    session_id: VALID_SESSION_ID,
    reconciliation_status: "reconciled",
    kas_usd_rate: "0.10000000",
    refund_kas_usd_rate: "0.9",
    refund_usd_value: "9.00",
    refunds: [
      refund("new", { refund_kas_usd_rate: exactRate, refund_usd_value: exactValue }),
      refund("numeric", { refund_kas_usd_rate: 0.125, refund_usd_value: 0 }),
      refund("old"),
      refund("null", { refund_kas_usd_rate: null, refund_usd_value: "1.00" }),
      refund("unsafe", { refund_kas_usd_rate: "=1+1", refund_usd_value: "@cmd" }),
    ],
  };
  const gatewayHeader = ["session_id", "order_id", "row_type", "refund_id", "refund_asset", "refund_asset_amount"];
  const newTail = ["refund_kas_usd_rate", "refund_usd_value"];
  const gatewayRows = [
    [VALID_SESSION_ID, 'a, "quoted"\nline', "order", "", "", ""],
    [VALID_SESSION_ID, "ORD-1", "refund", "new", "KAS", "1.00000000"],
    [VALID_SESSION_ID, "ORD-1", "refund", "old", "KAS", "1.00000000"],
    [VALID_SESSION_ID, "ORD-1", "refund", "unsafe", "KAS", "1.00000000"],
  ];
  const additions = [["0.9", "9.00"], [exactRate, exactValue], ["", "1.00"], ["=1+1", "@cmd"]];
  const encode = (header, rows) => [header, ...rows].map((r) => r.join(",")).join("\r\n");
  const proxy = async (body, name) => {
    const response = await proxyPayOpsExport("/v1/pay/export.csv", "csv", name, {
      baseUrl: "http://gateway.test",
      fetchImpl: async () => new Response(body, { status: 200 }),
    });
    assert.equal(response.status, 200);
    return parseCsv(await response.text());
  };
  const gatewayColumns = [...gatewayHeader, ...newTail];
  const gatewayCsv = toCsv(
    gatewayColumns,
    gatewayRows.map((row, i) => Object.fromEntries(gatewayColumns.map((column, j) => [column, [...row, ...additions[i]][j]]))),
  );
  const orders = await proxy(gatewayCsv, "orders.csv");
  const bookkeeping = await proxy(gatewayCsv, "bookkeeping.csv");
  const period = parseCsv(toCsv(PAY_ORDER_REFUND_EXPORT_COLUMNS, payOrderExportRowsWithRefunds([order])));

  const ordersPanel = fs.readFileSync(path.resolve("components/pay-ops-panel.tsx"), "utf8");
  const tax = fs.readFileSync(path.resolve("components/tax-export.tsx"), "utf8");
  assert.match(ordersPanel, /\/api\/pay\/export\?format=/);
  assert.match(tax, /Bookkeeping CSV/);
  assert.match(tax, /fetch\("\/api\/pay\/export\?"/);
  assert.match(tax, /columns=\{PAY_ORDER_REFUND_EXPORT_COLUMNS\}/);

  const filingTail = ["filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund"];
  const expectedGatewayCols = [...gatewayColumns, ...filingTail];
  assert.deepEqual(orders[0], expectedGatewayCols);
  assert.deepEqual(bookkeeping[0], expectedGatewayCols);
  assert.deepEqual(period[0], [
    ...PAY_ORDER_EXPORT_COLUMNS,
    "row_type", "refund_id", "refund_txid", "refund_kas", "refund_date_utc", "refund_asset", "refund_asset_amount",
    "refund_kas_usd_rate", "refund_usd_value",
    ...filingTail,
  ]);
  for (const csv of [orders, bookkeeping, period]) {
    assert.deepEqual(csv[1].slice(-5, -3), ["", ""], "sale");
    assert.deepEqual(csv[2].slice(-5, -3), [exactRate, exactValue], "refund with stored rate");
  }
  for (const csv of [orders, bookkeeping]) {
    assert.deepEqual(csv[3].slice(-5, -3), ["", ""], "older refund");
    assert.deepEqual(csv[4].slice(-5, -3), ["'=1+1", "'@cmd"]);
    gatewayRows.forEach((row, i) => assert.deepEqual(csv[i + 1].slice(0, -5), row));
  }
  assert.deepEqual(period[3].slice(-5, -3), ["0.125", "0"]);
  assert.deepEqual(period[4].slice(-5, -3), ["", ""], "older refund");
  assert.deepEqual(period[5].slice(-5, -3), ["", ""], "refund with null rate");
  assert.deepEqual(period[6].slice(-5, -3), ["'=1+1", "'@cmd"]);
  assert.equal(period[1][period[0].indexOf("kas_usd_rate")], "0.10000000");

  const legacy = encode(
    gatewayHeader.map(exportCsvField),
    gatewayRows.map((row) => row.map(exportCsvField)),
  );
  assert.deepEqual(await proxy(legacy, "legacy.csv"), [
    expectedGatewayCols,
    ...gatewayRows.map((row) => [...row, "", "", "", "", ""]),
  ]);

  const { parseGatewayJson } = await import("./safe-json.ts");
  assert.deepEqual(
    parseGatewayJson('{"refund_kas_usd_rate":0.12345678901234567890,"refund_usd_value":1e-8,"other":1.25}'),
    { refund_kas_usd_rate: "0.12345678901234567890", refund_usd_value: "1e-8", other: 1.25 },
  );

  for (const file of ["app/docs/pay/page.tsx", "lib/docs-markdown.ts"]) {
    const doc = fs.readFileSync(path.resolve(file), "utf8");
    for (const column of newTail) assert.ok(doc.includes(column), file + " " + column);
    assert.ok(doc.includes("Sale rows use the KAS/USD rate locked at checkout."), file);
    assert.ok(doc.includes("Refund rows use the KAS/USD rate on the day the refund completed."), file);
  }
});

test("dashboard refund CSV neutralizes formulas and quotes special characters", () => {
  const values = ["=SUM(A1:A2)", "+1", "-1", "@cmd", "\tcmd", "\rcmd", 'a,b"c\nd'];
  for (const value of values) {
    const order = {
      session_id: VALID_SESSION_ID,
      order_id: value,
      invoice_id: value,
      reconciliation_status: "reconciled",
      refunds: [{
        refund_id: value,
        status: "completed",
        asset: "KAS",
        refund_sompi: 100,
        tx_hash: value,
        completed_at: "2026-12-30T09:05:00Z",
      }],
    };
    const text = toCsv(PAY_ORDER_REFUND_EXPORT_COLUMNS, payOrderExportRowsWithRefunds([order]));
    const [headers, , refundCells] = parseCsv(text);
    const record = Object.fromEntries(headers.map((h, i) => [h, refundCells[i]]));
    const special = value.startsWith("a,");
    const expected = special ? value : "'" + value;
    for (const column of ["order_id", "invoice_id", "refund_id", "refund_txid", "kas_tx_id"]) {
      assert.equal(record[column], expected, column + " " + JSON.stringify(value));
    }
    if (special) assert.ok(text.includes('"a,b""c\nd"'));
    if (value.startsWith("\r")) assert.ok(text.includes("\"'\rcmd\""));
  }
});

test("dashboard refund CSV appends exact asset amounts for KAS, USDC and USDT", () => {
  const cases = [
    ["KAS", 1, "0.01", "0.00000001"],
    ["KAS", 150000000, "0.15", "1.50000000"],
    ["USDC", 100000000, "1.10", "1.100000"],
    ["USDC", 100000000, "0.000001", "0.000001"],
    ["USDT", 100000000, "2.05", "2.050000"],
    ["USDT", 100000000, "9007199254740993.123456", "9007199254740993.123456"],
    ["USDT", 100000000, "1E+2", "100.000000"],
  ];
  const order = {
    session_id: VALID_SESSION_ID,
    order_id: "=1+1",
    reconciliation_status: "reconciled",
    settlement_asset: "KAS",
    refunds: cases.map(([asset, sompi, usd], i) => ({
      refund_id: "rfd_" + i,
      status: "completed",
      asset,
      refund_sompi: sompi,
      refund_usd: usd,
      tx_hash: "=bad",
      completed_at: "2026-12-30T09:05:00Z",
    })),
  };
  const [headers, orderRow, ...refundRows] = parseCsv(
    toCsv(PAY_ORDER_REFUND_EXPORT_COLUMNS, payOrderExportRowsWithRefunds([order])),
  );
  assert.deepEqual(headers.slice(0, PAY_ORDER_EXPORT_COLUMNS.length), [...PAY_ORDER_EXPORT_COLUMNS]);
  assert.deepEqual(headers.slice(-12), [
    "row_type", "refund_id", "refund_txid", "refund_kas", "refund_date_utc", "refund_asset", "refund_asset_amount",
    "refund_kas_usd_rate", "refund_usd_value",
    "filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund",
  ]);
  assert.deepEqual(orderRow.slice(-12), ["order", "", "", "", "", "", "", "", "", "", "", ""]);
  assert.deepEqual(
    refundRows.map((r) => r.slice(-7, -5)),
    cases.map(([asset, , , expected]) => [asset, expected]),
  );
  for (const r of refundRows) assert.equal(r[headers.indexOf("order_id")], "'=1+1");

  const fallback = (settlement_asset) => payOrderExportRowsWithRefunds([{
    ...order,
    settlement_asset,
    refunds: [{ ...order.refunds[2], asset: null }],
  }])[1];
  assert.equal(fallback("USDC").refund_asset, "USDC");
  assert.equal(fallback("usdt:solana").refund_asset_amount, "1.100000");

  assert.throws(() => payOrderExportRowsWithRefunds([{
    ...order,
    refunds: [{ ...order.refunds[2], refund_usd: "0.0000001" }],
  }]), /A refund amount could not be read/);
});


const previewOrder = {
  session_id: VALID_SESSION_ID,
  reconciliation_status: "kas_confirmed",
  amount_usd: "4.50",
  kas_amount: "45",
  settlement_asset: "KAS",
  settlement_chain: "kaspa",
  kas_tx_id: VALID_KASPA_TXID,
  settlement_tx_hash: VALID_KASPA_TXID,
};

function renderPreview(receipts) {
  const code = [
    'import fs from "node:fs";',
    'import { createElement } from "react";',
    'import { createRequire } from "node:module";',
    'const req = createRequire(process.cwd() + "/package.json");',
    'const server = req("react-dom/server");',
    'globalThis.React = req("react");',
    'const mod = await import("./components/buyer-tax-receipt.tsx");',
    'const Component = mod.BuyerTaxReceipt ?? mod.default?.BuyerTaxReceipt;',
    'const receipts = JSON.parse(fs.readFileSync(0, "utf8"));',
    'console.log(JSON.stringify(receipts.map((receipt) => server.renderToStaticMarkup(createElement(Component, { receipt, compact: true })))));',
  ].join("\n");
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  const out = spawnSync(path.resolve("node_modules/.bin/tsx"), ["--input-type=module", "-e", code], {
    cwd: process.cwd(),
    env,
    encoding: "utf8",
    input: JSON.stringify(receipts),
  });
  assert.equal(out.status, 0, out.stderr);
  return JSON.parse(out.stdout);
}

function settlementCard(html) {
  const start = html.indexOf('data-testid="receipt-payout-tx"');
  assert.ok(start >= 0);
  const end = html.indexOf("</section>", start);
  return html.slice(start, end);
}

test("direct KAS dashboard order leaves payout_tx null and shows its txid under Settlement", () => {
  const direct = fromPayOrder(previewOrder);
  assert.equal(direct.payout_tx, null);
  assert.equal(direct.direct_kas_settlement_tx?.txid, VALID_KASPA_TXID);

  const separate = "ef".repeat(32);
  const onlySettlement = fromPayOrder({ ...previewOrder, kas_tx_id: null, settlement_tx_hash: separate });
  assert.equal(onlySettlement.payout_tx, null);
  const fallback = fromPayOrder({ ...previewOrder, settlement_tx_hash: null });
  assert.equal(fallback.payout_tx, null);
  const missingAsset = fromPayOrder({ ...previewOrder, settlement_asset: undefined });
  assert.equal(missingAsset.payout_tx, null);

  const cards = renderPreview([direct, onlySettlement, fallback]).map(settlementCard);
  for (const card of cards) {
    assert.match(card, />Settlement<\/h3>/);
    assert.doesNotMatch(card, /Stablecoin payout transaction/);
  }
  assert.ok(cards[0].includes(VALID_KASPA_TXID));
  assert.ok(cards[1].includes(separate));
  assert.ok(cards[2].includes(VALID_KASPA_TXID));
});

test("stablecoin dashboard order keeps payout_tx and the stablecoin heading", () => {
  const stable = fromPayOrder({
    ...previewOrder,
    reconciliation_status: "stablecoin_settled",
    settlement_asset: "USDC",
    settlement_chain: "base",
    settlement_tx_hash: VALID_EVM_HASH,
  });
  assert.equal(stable.payout_tx?.asset, "USDC");
  assert.equal(stable.payout_tx?.tx_hash, VALID_EVM_HASH);
  assert.equal(stable.direct_kas_settlement_tx, null);
  const [html] = renderPreview([stable]);
  const card = settlementCard(html);
  assert.match(card, />Stablecoin payout transaction<\/h3>/);
  assert.ok(card.includes(VALID_EVM_HASH));
});

test("dashboard order preview uses the item or product name and falls back to Payment", async () => {
  await captureWarnings(async () => {
    const names = (order) => fromPayOrder({ ...previewOrder, ...order }).line_items.map((item) => item.name);
    assert.deepEqual(names({ item_name: "Demo coffee" }), ["Demo coffee"]);
    assert.deepEqual(names({ item_name: " ", product_name: "Demo coffee" }), ["Demo coffee"]);
    assert.deepEqual(names({ line_items: [{ name: "Demo coffee", quantity: 1, unit_usd: "4.50" }] }), ["Demo coffee"]);
    assert.deepEqual(names({ line_items: [{ product_name: "Demo tea", quantity: 1, unit_usd: "4.50" }] }), ["Demo tea"]);
    assert.deepEqual(
      names({ line_items: [], itemized_receipt: { line_items: [{ name: "Demo coffee", quantity: 1, unit_usd: "4.50" }] } }),
      ["Demo coffee"],
    );
    assert.deepEqual(names({}), ["Payment"]);
    assert.deepEqual(names({ item_name: "", product_name: "  " }), ["Payment"]);
    assert.deepEqual(names({ line_items: [{ name: "", quantity: 1, unit_usd: "4.50" }] }), ["Payment"]);
    assert.equal(
      fromPayOrder({ ...previewOrder, line_items: [{ name: "Demo coffee", quantity: 1, unit_usd: "4.50" }] }).line_items[0].total_usd,
      "4.50",
    );

    // Payment link orders may only carry their product name on the public receipt.
    let calls = 0;
    const publicReceipt = (items) => async (url) => {
      calls += 1;
      assert.equal(url, "/api/pay/receipts/" + VALID_SESSION_ID);
      return new Response(JSON.stringify({ session_id: VALID_SESSION_ID, line_items: items }), { status: 200 });
    };
    const enriched = await withPublicReceiptItemNames(previewOrder, publicReceipt([{ name: "Demo coffee" }]));
    assert.equal(fromPayOrder(enriched).line_items[0].name, "Demo coffee");
    const defaulted = await withPublicReceiptItemNames(previewOrder, publicReceipt([{ name: "KasGate Pay purchase" }]));
    assert.equal(fromPayOrder(defaulted).line_items[0].name, "Payment");
    const unavailable = await withPublicReceiptItemNames(previewOrder, async () => new Response("", { status: 404 }));
    assert.equal(fromPayOrder(unavailable).line_items[0].name, "Payment");
    let completeCalls = 0;
    await withPublicReceiptItemNames({
      ...previewOrder,
      item_name: "Demo coffee",
      receipt_proof: { gateway_signature: "ab".repeat(64) },
    }, async () => {
      completeCalls += 1;
      throw new Error("should not fetch");
    });
    assert.equal(completeCalls, 0);
    assert.equal(calls, 2);

    const rendered = renderPreview([fromPayOrder(enriched), fromPayOrder(previewOrder)]);
    assert.ok(rendered[0].includes("Demo coffee"));
    assert.ok(rendered[1].includes(">Payment<"));
  });
});

const mainnetReceipt = {
  "session_id": "pay_2ade8b25a6e245118c19d5e2362ea75d",
  "order_id": "link-3ku26clr14",
  "invoice_id": null,
  "receipt_id": "rcpt_e5a4a62c137a01ae8a512eb02ad6224d",
  "network": "kaspa:mainnet",
  "status": "settled",
  "merchant_name": "KasGate Demo Store",
  "created_at": "2026-12-31T10:20:18.649040Z",
  "settled_at": "2026-12-31T10:20:18.060000Z",
  "rate_locked_at": "2026-12-31T10:18:03.532000Z",
  "amount_usd": "0.02",
  "kas_amount": "0.90629145",
  "gross_sompi": "90629145",
  "kas_usd_rate": "0.02211659",
  "platform_fee_kas": "0.00000000",
  "platform_fee_usd": "0.00",
  "net_settlement_kas": "0.90629145",
  "net_settlement_usd": "0.02",
  "settlement_asset": "KAS",
  "settlement_chain": "kaspa",
  "rail": "kas:kaspa",
  "line_items": [
    {
      "name": "Demo coffee",
      "quantity": 1,
      "unit_price_usd": "0.02",
      "total_usd": "0.02",
      "sku": null
    }
  ],
  "kaspa_input_tx": {
    "txid": "6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa",
    "explorer_url": "https://explorer.kaspa.org/txs/6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa"
  },
  "payout_tx": null,
  "signed_receipt": {
    "signed": true,
    "receipt_id": "rcpt_e5a4a62c137a01ae8a512eb02ad6224d",
    "key_id": "1fec11980cf4cc47dbd2138e912b2fbdf4f5d0bd1297f25fd5565ef2a055d291",
    "signature": "f06002b49c8d8039752a676fa7921b254c609e2798dbe6ad65ce0c64467d88752c631b5b9a69627ede27035f17cdfeecb8538cd3e0a8d2a9c3f777ddd48232de",
    "keys_url": "https://gw.kasgate.app/.well-known/kasgate-keys.json",
    "receipt_url": "https://gw.kasgate.app/v1/receipts/6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa",
    "proof": {
      "txid": "6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa",
      "key_id": "1fec11980cf4cc47dbd2138e912b2fbdf4f5d0bd1297f25fd5565ef2a055d291",
      "scheme": "kasgate-receipt-v2",
      "network": "kaspa:mainnet",
      "settled_at": "2026-12-31T10:20:18.060Z",
      "endpoint_slug": "pay-unverified/ed243606-3c97-4ec0-8603-d9dd33bcbcea",
      "gateway_origin": "https://gw.kasgate.app",
      "request_sha256": "32ba9fd0e871f387611b60a61e8697c54cf19508190dc52deeb9f675db3a68fe",
      "response_sha256": "4cc722e478248b172c2b7a288b3e8843ae3ebc00ac004cfb9479d8048f00baf8",
      "response_status": 200,
      "gateway_signature": "f06002b49c8d8039752a676fa7921b254c609e2798dbe6ad65ce0c64467d88752c631b5b9a69627ede27035f17cdfeecb8538cd3e0a8d2a9c3f777ddd48232de"
    }
  }
};
const mainnetOrder = {
  "session_id": "pay_2ade8b25a6e245118c19d5e2362ea75d",
  "order_id": "link-3ku26clr14",
  "invoice_id": null,
  "network": "kaspa:mainnet",
  "status": "settled",
  "reconciliation_status": "reconciled",
  "demo": false,
  "rail": "kas:kaspa",
  "settlement_asset": "KAS",
  "settlement_chain": "kaspa",
  "amount_usd": "0.02",
  "kas_amount": "0.90629145",
  "gross_sompi": "90629145",
  "kas_usd_rate": "0.02211659",
  "line_items": null,
  "kas_tx_id": "6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa",
  "settlement_tx_hash": "6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa",
  "receipt_id": "rcpt_e5a4a62c137a01ae8a512eb02ad6224d",
  "receipt_proof": {
    "txid": "6ec9ad4fe671b09d7d7ca7fc3f4d55101806cd9212df87a4fb27475e8ea5a8fa",
    "key_id": "1fec11980cf4cc47dbd2138e912b2fbdf4f5d0bd1297f25fd5565ef2a055d291",
    "scheme": "kasgate-receipt-v2",
    "network": "kaspa:mainnet",
    "settled_at": "2026-12-31T10:20:18.060Z",
    "endpoint_slug": "pay-unverified/ed243606-3c97-4ec0-8603-d9dd33bcbcea",
    "gateway_origin": "https://gw.kasgate.app",
    "request_sha256": "32ba9fd0e871f387611b60a61e8697c54cf19508190dc52deeb9f675db3a68fe",
    "response_sha256": "4cc722e478248b172c2b7a288b3e8843ae3ebc00ac004cfb9479d8048f00baf8",
    "response_status": 200,
    "gateway_signature": "f06002b49c8d8039752a676fa7921b254c609e2798dbe6ad65ce0c64467d88752c631b5b9a69627ede27035f17cdfeecb8538cd3e0a8d2a9c3f777ddd48232de"
  },
  "itemized_receipt": {
    "scheme": "kasgate-pay-itemized-receipt-v1",
    "network": "kaspa:mainnet",
    "key_id": "1fec11980cf4cc47dbd2138e912b2fbdf4f5d0bd1297f25fd5565ef2a055d291",
    "receipt_id": "rcpt_e5a4a62c137a01ae8a512eb02ad6224d",
    "session_id": "pay_2ade8b25a6e245118c19d5e2362ea75d",
    "line_items": [],
    "signature": "5c0682d691834bf5b5e114caf52ac2bd13ba28076d019393a878018ed4c689a120e18075848fd7ef9cae198ab6d67c2ea3cb00a77bf4f63544b4559d4b672ed3"
  }
};

test("Mainnet dashboard preview fills the item and signature from the public receipt", async () => {
  const order = structuredClone(mainnetOrder);
  const snapshot = structuredClone(order);
  const calls = [];
  const fetcher = async (url, init) => {
    calls.push({ url, init });
    return new Response(JSON.stringify(mainnetReceipt), {
      status: 200,
      headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
    });
  };

  const enriched = await withPublicReceiptItemNames(order, fetcher);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/pay/receipts/pay_2ade8b25a6e245118c19d5e2362ea75d");
  assert.equal(calls[0].init.cache, "no-store");
  const preview = fromPayOrder(enriched, "KasGate Demo Store", "https://gw.kasgate.app");
  assert.equal(preview.line_items[0].name, "Demo coffee");
  assert.equal(preview.signed_receipt.signature, mainnetReceipt.signed_receipt.signature);
  assert.equal(preview.signed_receipt.key_id, mainnetReceipt.signed_receipt.key_id);
  assert.equal(preview.payout_tx, null);
  assert.deepEqual(order, snapshot);
  assert.deepEqual(enriched.itemized_receipt, snapshot.itemized_receipt);
  assert.deepEqual(enriched.receipt_proof, snapshot.receipt_proof);

  const [html] = renderPreview([preview]);
  assert.ok(html.includes("Demo coffee"));
  const signature = mainnetReceipt.signed_receipt.signature;
  assert.ok(html.includes(signature.slice(0, 14) + "..." + signature.slice(-12)));
});

test("Mainnet dashboard preview fetches each missing field independently", async () => {
  for (const merchantProof of [null, {}, { key_id: mainnetReceipt.signed_receipt.key_id }]) {
    const order = { ...structuredClone(mainnetOrder), item_name: "Merchant coffee", receipt_proof: merchantProof };
    let calls = 0;
    const enriched = await withPublicReceiptItemNames(order, async () => {
      calls += 1;
      return new Response(JSON.stringify(mainnetReceipt));
    });
    assert.equal(calls, 1);
    const preview = fromPayOrder(enriched, null, "https://gw.kasgate.app");
    assert.equal(preview.line_items[0].name, "Merchant coffee");
    assert.equal(preview.signed_receipt.signed, true);
    assert.equal(preview.signed_receipt.signature, mainnetReceipt.signed_receipt.signature);
    assert.equal(preview.signed_receipt.receipt_url, mainnetReceipt.signed_receipt.receipt_url);
  }

  const noItems = { ...structuredClone(mainnetReceipt), line_items: [] };
  const withoutProof = { ...structuredClone(mainnetOrder), receipt_proof: null };
  const signatureOnly = await withPublicReceiptItemNames(withoutProof, async () => new Response(JSON.stringify(noItems)));
  assert.equal(fromPayOrder(signatureOnly).signed_receipt.signature, mainnetReceipt.signed_receipt.signature);
  assert.equal(fromPayOrder(signatureOnly).line_items[0].name, "Payment");

  const unsigned = { ...structuredClone(mainnetReceipt), signed_receipt: { signed: false, signature: null, proof: null } };
  const itemOnly = await withPublicReceiptItemNames(withoutProof, async () => new Response(JSON.stringify(unsigned)));
  assert.equal(fromPayOrder(itemOnly).line_items[0].name, "Demo coffee");
  assert.equal(fromPayOrder(itemOnly).signed_receipt.signature, null);
  assert.equal(fromPayOrder(itemOnly).signed_receipt.signed, false);

  const nested = structuredClone(mainnetReceipt);
  delete nested.signed_receipt.signature;
  const fromProof = await withPublicReceiptItemNames(withoutProof, async () => new Response(JSON.stringify(nested)));
  assert.equal(fromPayOrder(fromProof).signed_receipt.signature, mainnetReceipt.signed_receipt.proof.gateway_signature);

  // The public signature replaces neither an existing legacy signature nor the separate itemized receipt signature.
  const existing = {
    ...structuredClone(mainnetOrder),
    receipt_proof: { ...mainnetOrder.receipt_proof, signature: "existing-signature" },
  };
  const preserved = await withPublicReceiptItemNames(existing, async () => new Response(JSON.stringify(mainnetReceipt)));
  assert.equal(fromPayOrder(preserved).signed_receipt.signature, "existing-signature");
});

async function captureWarnings(fn) {
  const original = console.warn;
  const warnings = [];
  console.warn = (...args) => {
    warnings.push(args);
  };
  try {
    return { result: await fn(), warnings };
  } finally {
    console.warn = original;
  }
}

test("dashboard receipt fallback rejects mismatched data and keeps existing fallbacks on errors", async () => {
  await captureWarnings(async () => {
    const order = { ...structuredClone(mainnetOrder), receipt_proof: null };
    const variants = [
      { ...mainnetReceipt, session_id: VALID_SESSION_ID },
      { ...mainnetReceipt, network: "kaspa:testnet-10" },
      { ...mainnetReceipt, signed_receipt: { ...mainnetReceipt.signed_receipt, receipt_id: "rcpt_other" }, line_items: [] },
      { ...mainnetReceipt, signed_receipt: { ...mainnetReceipt.signed_receipt, signature: { value: "bad" }, proof: null }, line_items: [] },
    ];
    for (const data of variants) {
      const out = await withPublicReceiptItemNames(order, async () => new Response(JSON.stringify(data)));
      assert.deepEqual(out, order);
    }
    for (const fetcher of [
      async () => new Response("", { status: 404 }),
      async () => new Response("", { status: 429 }),
      async () => new Response("not json"),
      async () => { throw new TypeError("Failed to fetch"); },
    ]) {
      const out = await withPublicReceiptItemNames(order, fetcher);
      assert.deepEqual(out, order);
    }
    let calls = 0;
    await withPublicReceiptItemNames({ ...order, status: "pending", reconciliation_status: "pending" }, async () => {
      calls += 1;
      return new Response(JSON.stringify(mainnetReceipt));
    });
    assert.equal(calls, 0);
  });
});

test("dashboard receipt fallback renders public receipt values as escaped text", async () => {
  const data = structuredClone(mainnetReceipt);
  data.line_items[0].name = '<img src=x onerror="alert(1)"><script>alert(2)<\/script>';
  data.signed_receipt.signature = '<svg/onload=alert(3)>';
  data.signed_receipt.receipt_url = "javascript:alert(4)";
  const order = { ...structuredClone(mainnetOrder), receipt_proof: null };
  const enriched = await withPublicReceiptItemNames(order, async () => new Response(JSON.stringify(data)));
  const preview = fromPayOrder(enriched, null, "https://gw.kasgate.app");
  assert.equal(preview.signed_receipt.receipt_url, null);
  const [html] = renderPreview([preview]);
  assert.ok(html.includes("&lt;img"));
  assert.ok(html.includes("&lt;script&gt;"));
  assert.ok(html.includes("&lt;svg/onload=alert(3)&gt;"));
  assert.ok(!html.includes("<img src=x"));
  assert.ok(!html.includes("<script>alert(2)<\/script>"));
  assert.ok(!html.includes("<svg/onload=alert(3)>"));
  assert.ok(!html.includes("javascript:alert"));
});

test("dashboard receipt fallback preserves signed itemized receipts and replaces gateway default names", async () => {
  const order = {
    ...structuredClone(mainnetOrder),
    itemized_receipt: {
      ...structuredClone(mainnetOrder.itemized_receipt),
      line_items: [{ name: "KasGate Pay purchase", quantity: 1, unit_usd: "0.02" }],
    },
  };
  const enriched = await withPublicReceiptItemNames(order, async () => new Response(JSON.stringify(mainnetReceipt)));
  assert.equal(fromPayOrder(enriched).line_items[0].name, "Demo coffee");
  assert.equal(enriched.itemized_receipt.line_items[0].name, "KasGate Pay purchase");
});

test("dashboard receipt preview logs failed lookups without sensitive data and renders fallbacks", async () => {
  const order = {
    ...structuredClone(mainnetOrder),
    receipt_proof: null,
    payer_address: "kaspa:privatepayeraddress",
  };
  const signature = mainnetReceipt.signed_receipt.signature;
  const token = "secret-token";
  const email = "buyer@example.com";
  const cases = [
    [async () => new Response(JSON.stringify({ signature, token, email }), { status: 503 }), "HTTP 503"],
    [async () => new Response("", { status: 429 }), "HTTP 429"],
    [async () => { throw new TypeError("Failed to fetch"); }, "Failed to fetch"],
    [async () => new Response(signature.slice(0, 8) + " invalid json"), "Invalid JSON response"],
    [
      async () => {
        throw new Error(
          "Failed to fetch https://kasgate.app/api/pay/receipts/" + order.session_id +
          " Bearer " + token + " " + email + " " + signature + " " + order.session_id,
        );
      },
      "Failed to fetch",
    ],
  ];
  for (const [fetcher, expected] of cases) {
    const { result, warnings } = await captureWarnings(() => withPublicReceiptItemNames(order, fetcher));
    assert.equal(warnings.length, 1);
    assert.equal(warnings[0][0], "Dashboard public receipt lookup failed.");
    assert.equal(warnings[0][1].order_id, order.order_id);
    assert.ok(warnings[0][1].error.includes(expected), warnings[0][1].error);
    const logged = JSON.stringify(warnings);
    for (const sensitive of [signature, signature.slice(0, 8), token, email, order.session_id, order.payer_address]) {
      assert.ok(!logged.includes(sensitive));
    }
    assert.deepEqual(result, order);
  }

  const { result, warnings } = await captureWarnings(() =>
    withPublicReceiptItemNames(order, async () => new Response("", { status: 404 })),
  );
  assert.equal(warnings[0][1].error, "HTTP 404");
  const preview = fromPayOrder(result);
  assert.equal(preview.line_items[0].name, "Payment");
  assert.equal(preview.signed_receipt.signature, null);
  const [html] = renderPreview([preview]);
  assert.ok(html.includes(">Payment<"));
  assert.match(html, /data-testid="receipt-signature"[^>]*>Not available</);

  const success = await captureWarnings(() =>
    withPublicReceiptItemNames(order, async () => new Response(JSON.stringify(mainnetReceipt))),
  );
  assert.deepEqual(success.warnings, []);

  const noOrderId = await captureWarnings(() =>
    withPublicReceiptItemNames({ ...order, order_id: null }, async () => new Response("", { status: 500 })),
  );
  assert.equal(noOrderId.warnings[0][1].order_id, null);
  assert.ok(!JSON.stringify(noOrderId.warnings).includes(order.session_id));
});

test("dashboard sales summary shows exactly eight KAS decimals", () => {
  const totals = sumConfirmedPayOrders([
    { session_id: "s1", reconciliation_status: "kas_confirmed", amount_usd: "1", net_settlement_kas: "100.00000001", net_settlement_sompi: "10000000001" },
    { session_id: "s2", reconciliation_status: "reconciled", amount_usd: "1", net_settlement_kas: "0.00000002" },
    { session_id: "s3", reconciliation_status: "pending", amount_usd: "1", net_settlement_kas: "50" },
  ]);
  assert.equal(totals.netSompi, "10000000003");
  const summary = computeSalesSummary({
    confirmedPayOrders: totals,
    analytics: { total_calls: 1, merchant_sompi: "123456789", usd_value: "0" },
  });
  assert.equal(summary.totalKasFormatted, "101.23456792 KAS");
  assert.equal(computeSalesSummary({}).totalKasFormatted, "0.00000000 KAS");
  assert.equal(formatKasSummary(0.6), "0.60000000 KAS");
});

function signedStatus(html) {
  const match = html.match(/data-testid="receipt-signed-status">([^<]*)</);
  assert.ok(match);
  return match[1];
}

test("dashboard receipt shows Signed when a receipt signature exists", () => {
  const signature = "ab".repeat(64);
  const receipts = [
    { receipt_proof: { signature } },
    { receipt_proof: { gateway_signature: signature } },
    { receipt_proof: { key_id: "k1" }, public_signed_receipt: { signature } },
  ].map((fields) => fromPayOrder({ ...previewOrder, ...fields }));
  for (const receipt of receipts) {
    assert.equal(receipt.signed_receipt.signed, true);
    assert.equal(receipt.signed_receipt.signature, signature);
  }
  for (const html of renderPreview(receipts)) {
    assert.equal(signedStatus(html), BUYER_RECEIPT_COPY.verifiedBadge);
  }
});

test("dashboard receipt shows Not available when no receipt signature exists", () => {
  const receipts = [
    {},
    { receipt_proof: { key_id: "k1" } },
    { receipt_proof: { signature: "" } },
    { receipt_proof: { signature: "   ", gateway_signature: " \t " } },
    { receipt_proof: { signature: null, gateway_signature: null } },
    { receipt_proof: { signature: { value: "bad" }, gateway_signature: 123 } },
    { public_signed_receipt: {} },
    { public_signed_receipt: { signature: "   " } },
  ].map((fields) => fromPayOrder({ ...previewOrder, ...fields }));
  for (const receipt of receipts) {
    assert.equal(receipt.signed_receipt.signed, false);
    assert.equal(receipt.signed_receipt.signature, null);
  }
  for (const html of renderPreview(receipts)) {
    assert.equal(signedStatus(html), BUYER_RECEIPT_COPY.notAvailable);
  }
});
