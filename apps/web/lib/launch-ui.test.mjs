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

// ---- QA round 2 fixes -------------------------------------------------------------------------------------------

test("csv: formula triggers hidden behind whitespace, control characters or a BOM are neutralised", () => {
  for (const v of [" =1+1", "\n=1+1", "\uFEFF=1+1", "\uFF1D1+1", "\u0000=1+1", "\u00A0@SUM(A1)", "\t", "|cmd", " \uFF0B1", "\u200B-2"]) {
    assert.equal(neutralizeFormula(v), "'" + v, JSON.stringify(v));
  }
  for (const v of ["plain", " text", "a=b", "1+1", "\uFEFFplain", "   "]) assert.equal(neutralizeFormula(v), v, JSON.stringify(v));
  assert.equal(csvField(" =1+1"), "' =1+1");
});

test("export paging: stops early once rows are older than the range and flags the row cap", async () => {
  const { collectPages, EXPORT_TRUNCATED_MESSAGE } = await import("./export-paging.ts");
  const range = { from: "2026-12-01", to: "2026-12-10" };
  // 5 rows a day from 2026-12-20 back to 2026-11-01, newest first.
  const days = [];
  for (let d = Date.UTC(2026, 11, 20); d >= Date.UTC(2026, 10, 1); d -= 86_400_000) for (let i = 0; i < 5; i++) days.push(new Date(d).toISOString());
  const rows = days.map((created_at) => ({ created_at, settled_at: created_at }));
  let calls = 0;
  const fetchPage = async (limit, offset) => {
    calls++;
    return rows.slice(offset, offset + limit);
  };
  const early = await collectPages(fetchPage, range, (r) => r.created_at, undefined, 10, 50);
  assert.equal(early.truncated, false);
  assert.ok(calls < 50 && calls < Math.ceil(rows.length / 10), "stopped before reading the whole list: " + calls);
  assert.ok(early.rows.some((r) => r.created_at.startsWith("2026-11-30")));

  // A row created before the range but settled inside it keeps paging alive.
  const late = [{ created_at: "2026-11-20T00:00:00Z", settled_at: "2026-12-05T00:00:00Z" }];
  const mixed = [...rows.slice(0, 100), ...late, ...rows.slice(100)];
  const kept = await collectPages(async (limit, offset) => mixed.slice(offset, offset + limit), range, (r) => r.created_at, (r) => (r.settled_at > r.created_at ? r.settled_at : r.created_at), 10, 50);
  assert.ok(kept.rows.includes(late[0]), "late-settled row is still fetched");

  // More rows inside the range than the cap allows: truncated.
  const dense = Array.from({ length: 40 }, (_, i) => ({ created_at: "2026-12-05T00:00:0" + (i % 10) + "Z" }));
  const cut = await collectPages(async (limit, offset) => dense.slice(offset, offset + limit), range, (r) => r.created_at, undefined, 10, 3);
  assert.equal(cut.rows.length, 30);
  assert.equal(cut.truncated, true);

  // Exactly the cap, and the list ends there: not truncated.
  const ended = await collectPages(async (limit, offset) => dense.slice(0, 30).slice(offset, offset + limit).concat(offset + limit === 30 ? [] : []), range, (r) => r.created_at, undefined, 10, 3);
  assert.equal(ended.truncated, true, "a full last page at the cap cannot rule out more rows");
  const short = await collectPages(async (limit, offset) => dense.slice(0, 25).slice(offset, offset + limit), range, (r) => r.created_at, undefined, 10, 3);
  assert.equal(short.truncated, false);

  // Unavailable list (null) is an empty, complete export.
  const none = await collectPages(async () => null, range, (r) => r.created_at);
  assert.deepEqual(none, { rows: [], truncated: false });
  assert.match(EXPORT_TRUNCATED_MESSAGE, /10,000-row limit; narrow the date range/);
});

test("auto.js legal links use data-legal-base or the script origin, never the API base or testnet", () => {
  assert.ok(KASGATE_PAY_AUTO_JS.includes('var LEGAL_ORIGIN = "https://kasgate.app";'));
  assert.ok(KASGATE_PAY_AUTO_JS.includes('attr("data-legal-base")'));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("function legalUrl(path) { return config.legalBase + path; }"));
  assert.ok(!KASGATE_PAY_AUTO_JS.includes("https://testnet.kasgate.app"));
  assert.ok(!KASGATE_PAY_AUTO_JS.includes("config.apiBase || LEGAL_ORIGIN"));
});

test("pay sessions: retired Tron rail variants are refused with unsupported_rail", async () => {
  const { checkCreateSessionRequest } = await import("./kasgate-pay.ts");
  const base = { merchant_id: "demo-store", amount_usd: "29.00", settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY", demo: true };
  for (const [asset, chain] of [["USDT", "trc20"], ["usdt", "TRC20"], [" USDT", "trc20 "], ["tron", "usdt"], ["TRON", " USDT"]]) {
    const r = checkCreateSessionRequest({ ...base, settlement_asset: asset, settlement_chain: chain });
    assert.equal(r.ok, false, asset + ":" + chain);
    assert.equal(r.code, "unsupported_rail", asset + ":" + chain);
  }
  const unknown = checkCreateSessionRequest({ ...base, settlement_asset: "USDC", settlement_chain: "ethereum" });
  assert.equal(unknown.ok, false);
  assert.equal(unknown.code, "unsupported_rail");
});
