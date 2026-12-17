import assert from "node:assert/strict";
import test from "node:test";
import { csvField, exportFileName, neutralizeFormula, payOrderExportRows, PAY_ORDER_EXPORT_COLUMNS, SETTLEMENT_EXPORT_COLUMNS, settlementExportRows, toCsv, toJsonExport } from "./csv-export.ts";
import { buildCallFeePreview, buildPayFeePreview, GATEKEEPER_FEE_RULE_TEXT, PAY_FEE_RULE_TEXT, payFeeSompi, SWAP_SPREAD_LABEL } from "./fee-preview.ts";
import { availableWalletAdapters, buildKaspaUri, kaspaUriAdapter, kaswareAdapter, sompiToUriAmount } from "./wallet-adapter.ts";
import { encodeQr, qrSvgPath } from "./qr.ts";
import { KASGATE_PAY_QR_JS } from "./kasgate-pay-qr-js.ts";
import { KASGATE_PAY_AUTO_JS } from "./kasgate-pay-auto-js.ts";

const ADDR = "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk";

// ---- CSV / JSON export ------------------------------------------------------------------------------------------

test("csv: formula-injection prefixes are neutralised with a leading quote", () => {
  for (const p of ["=", "+", "-", "@", "\t", "\r"]) assert.equal(neutralizeFormula(p + "SUM(A1)"), "'" + p + "SUM(A1)");
  assert.equal(neutralizeFormula("plain"), "plain");
  assert.equal(neutralizeFormula(""), "");
  assert.equal(csvField("=HYPERLINK(\"http://x\")"), "\"'=HYPERLINK(\"\"http://x\"\")\"");
  assert.equal(csvField("\rcmd"), "\"'\rcmd\"");
});

test("csv: RFC 4180 quoting, CRLF rows, empty nulls, numbers untouched", () => {
  assert.equal(csvField("a,b"), "\"a,b\"");
  assert.equal(csvField("say \"hi\""), "\"say \"\"hi\"\"\"");
  assert.equal(csvField("line1\nline2"), "\"line1\nline2\"");
  assert.equal(csvField(null), "");
  assert.equal(csvField(undefined), "");
  assert.equal(csvField(-5), "-5");
  assert.equal(csvField(12345678901234567890n), "12345678901234567890");
  const out = toCsv(["a", "b"], [{ a: "x", b: "1,2" }, { a: "@me", b: null }]);
  assert.equal(out, "a,b\r\nx,\"1,2\"\r\n'@me,\r\n");
});

test("csv: settlement and Pay order rows map every column", () => {
  const rows = settlementExportRows(
    [{ id: "s1", tx_id: "ab".repeat(32), endpoint_id: "e1", merchant_id: "m1", network: "kaspa:testnet-10", payment_scheme: "kaspa-utxo-v1", payer_address: null,
       merchant_address: ADDR, treasury_address: null, amount_sompi: "100000000", merchant_amount_sompi: "99000000", fee_amount_sompi: "1000000",
       kas_usd_rate: "0.1", usd_value_at_settlement: "0.10", status: "settled", failure_reason: null, request_method: "GET", request_path: "/v1/x",
       upstream_status_code: 200, payment_nonce: null, payment_identifier: null, created_at: "2026-12-17T00:00:00Z", settled_at: "2026-12-17T00:00:01Z" }],
    new Map([["e1", "weather"]]),
  );
  assert.deepEqual(Object.keys(rows[0]).sort(), [...SETTLEMENT_EXPORT_COLUMNS].sort());
  assert.equal(rows[0].endpoint_slug, "weather");
  const csv = toCsv(SETTLEMENT_EXPORT_COLUMNS, rows);
  assert.ok(csv.startsWith("settled_at_utc,created_at_utc,tx_id,"));
  const orders = payOrderExportRows([{ session_id: "pay_" + "0".repeat(32), reconciliation_status: "reconciled", item_name: "=cmd|' /C calc'!A0", amount_usd: "4.99" }]);
  assert.deepEqual(Object.keys(orders[0]).sort(), [...PAY_ORDER_EXPORT_COLUMNS].sort());
  assert.ok(toCsv(PAY_ORDER_EXPORT_COLUMNS, orders).includes("'=cmd|' /C calc'!A0"));
  const json = JSON.parse(toJsonExport("pay-orders", PAY_ORDER_EXPORT_COLUMNS, orders, new Date("2026-12-17T00:00:00Z")));
  assert.equal(json.count, 1);
  assert.equal(json.rows[0].item_name, "=cmd|' /C calc'!A0");
  assert.equal(json.rows[0].order_id, null);
  assert.equal(exportFileName("settlements", "csv", new Date("2026-12-17T10:00:00Z")), "kasgate-settlements-2026-12-17.csv");
});

// ---- 4-line pre-sign fee preview --------------------------------------------------------------------------------

test("fee preview: Pay is 0% under 26.67 KAS and 0.75% from 26.67 KAS", () => {
  assert.equal(PAY_FEE_RULE_TEXT, "0% under 26.67 KAS, 0.75% from 26.67 KAS");
  assert.equal(payFeeSompi(2_000_000_000n), 0n); // 20 KAS
  assert.equal(payFeeSompi(2_667_000_000n), 20_002_500n); // 26.67 KAS -> 0.75%
  assert.equal(payFeeSompi(10_000_000_000n), 75_000_000n); // 100 KAS -> 0.75 KAS
  assert.equal(payFeeSompi(10_000_000_000n, 0), 0n); // launch tier
  const small = buildPayFeePreview({ amountUsd: "4.99", orderSompi: 4_990_000_000n / 100n });
  assert.deepEqual(small.map((l) => l.label), ["Call / Order", "KasGate Fee", "L1 Network Fee"]);
  assert.equal(small[1].value, "0 KAS");
  assert.equal(small[1].detail, "0% under 26.67 KAS");
  const big = buildPayFeePreview({ amountUsd: "10.00", orderSompi: 10_000_000_000n, swapSpreadBps: 50 });
  assert.deepEqual(big.map((l) => l.label), ["Call / Order", "KasGate Fee", "L1 Network Fee", SWAP_SPREAD_LABEL]);
  assert.equal(big[1].value, "0.75 KAS");
  assert.equal(big[3].value, "0.5%");
  assert.equal(SWAP_SPREAD_LABEL, "Swap Spread (includes 0.4% partner fee)");
});

test("fee preview: 402 / GateKeeper is 1.0% with no swap line", () => {
  const lines = buildCallFeePreview({ priceSompi: 10_000_000_000n, minOutputSompi: 20_000_000n, priceUsd: "10.00" });
  assert.deepEqual(lines.map((l) => l.key), ["order", "kasgate_fee", "network_fee"]);
  assert.equal(lines[1].detail, GATEKEEPER_FEE_RULE_TEXT);
  assert.equal(lines[1].value, "1 KAS");
});

// ---- WalletAdapter ----------------------------------------------------------------------------------------------

test("wallet: kaspa: URI with exact amount, label and message", () => {
  assert.equal(sompiToUriAmount(1_250_000_000n), "12.5");
  assert.equal(sompiToUriAmount(1n), "0.00000001");
  assert.equal(buildKaspaUri({ address: ADDR, amountSompi: 1_250_000_000n }), ADDR + "?amount=12.5");
  assert.equal(buildKaspaUri({ address: ADDR.toUpperCase(), amountSompi: 100_000_000n, label: "KasGate Pay", message: "Order #1" }), ADDR + "?amount=1&label=KasGate%20Pay&message=Order%20%231");
  assert.throws(() => buildKaspaUri({ address: "bitcoin:abc", amountSompi: 1n }));
  assert.throws(() => buildKaspaUri({ address: ADDR, amountSompi: 0n }));
});

test("wallet: URI adapter is always available; KasWare only when installed", async () => {
  const opened = [];
  const uri = kaspaUriAdapter((u) => opened.push(u));
  assert.equal(uri.isAvailable(), true);
  assert.deepEqual(await uri.pay({ address: ADDR, amountSompi: 100_000_000n }), { kind: "handoff", uri: ADDR + "?amount=1" });
  assert.deepEqual(opened, [ADDR + "?amount=1"]);
  assert.equal(kaswareAdapter().isAvailable(), false);
  assert.deepEqual(availableWalletAdapters(() => {}).map((a) => a.id), ["kaspa-uri"]);
  const sent = [];
  globalThis.window = { kasware: {
    requestAccounts: async () => [ADDR], getAccounts: async () => [ADDR], signMessage: async () => "",
    sendKaspa: async (to, sompi) => { sent.push([to, sompi]); return JSON.stringify({ id: "ab".repeat(32) }); },
  } };
  try {
    assert.deepEqual(availableWalletAdapters(() => {}).map((a) => a.id), ["kasware", "kaspa-uri"]);
    assert.deepEqual(await kaswareAdapter().pay({ address: ADDR, amountSompi: 150_000_000n }), { kind: "broadcast", txid: "ab".repeat(32) });
    assert.deepEqual(sent, [[ADDR, 150_000_000]]);
    globalThis.window.kasware.sendKaspa = async () => { const e = new Error("User rejected"); e.code = 4001; throw e; };
    assert.equal((await kaswareAdapter().pay({ address: ADDR, amountSompi: 1n })).kind, "rejected");
  } finally {
    delete globalThis.window;
  }
});

// ---- auto.js: QR port, fee preview, consent and plain-language copy ----------------------------------------------

test("auto.js QR port encodes exactly like lib/qr.ts", () => {
  const KGQR = new Function(KASGATE_PAY_QR_JS + "\nreturn KGQR;")();
  for (const text of [ADDR + "?amount=12.5", ADDR + "?amount=0.00000001", "kaspatest:short?amount=1", "x".repeat(300)]) {
    const a = encodeQr(text);
    const b = KGQR.encodeQr(text);
    assert.equal(b.size, a.size);
    assert.equal(KGQR.qrSvgPath(b, 4), qrSvgPath(a, 4));
  }
});

test("auto.js parses and ships the pre-sign preview, wallets and the Terms consent line", () => {
  assert.doesNotThrow(() => new Function(KASGATE_PAY_AUTO_JS));
  for (const s of ["Call / Order", "KasGate Fee", "L1 Network Fee", "Swap Spread (includes 0.4% partner fee)", "0% under 26.67 KAS, 0.75% from 26.67 KAS",
    "By paying you agree to the ", "/legal/terms", "/legal/risk", "Pay with KasWare", "Open in Kaspa wallet", "KGQR.encodeQr", "Waiting for payment", "Confirming on Kaspa", "Paid"]) {
    assert.ok(KASGATE_PAY_AUTO_JS.includes(s), s);
  }
  assert.ok(!KASGATE_PAY_AUTO_JS.includes("Pay KAS on L1"));
  assert.ok(!KASGATE_PAY_AUTO_JS.includes("with both outputs before"));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("0% under 26.67 KAS"));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("testnet-10 launch tier"));
});
