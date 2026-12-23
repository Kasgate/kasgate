import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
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
    "425.0000",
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
