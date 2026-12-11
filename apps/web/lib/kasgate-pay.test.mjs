import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import {
  base58Decode,
  buildEmbedSnippet,
  canonicalJson,
  checkConfirmRequest,
  checkCreateSessionRequest,
  completedSteps,
  getRail,
  isEvmAddress,
  isKaspaTestnetAddress,
  isPayReceiptV1,
  isSettlementRailId,
  isSolanaAddress,
  isTronAddress,
  isValidSessionId,
  isValidTn10Txid,
  KASGATE_PAY_SCRIPT_URL,
  PAY_STEPS,
  parseUsdPrice,
  quoteSompi,
  receiptSignedPayload,
  SETTLEMENT_RAILS,
  validateSettlementAddress,
} from "./kasgate-pay.ts";
import { KASGATE_PAY_AUTO_JS } from "./kasgate-pay-auto-js.ts";

const RAIL_IDS = ["usdc:base", "usdc:solana", "usdt:bnb", "usdt:trc20", "usdt:base", "usdt:solana", "kas:kaspa"];

test("all seven settlement rails are defined with valid sample addresses", () => {
  assert.deepEqual(SETTLEMENT_RAILS.map((r) => r.id), RAIL_IDS);
  for (const rail of SETTLEMENT_RAILS) {
    assert.ok(rail.label && rail.badge, rail.id);
    const checked = validateSettlementAddress(rail.id, rail.sampleAddress);
    assert.equal(checked.ok, true, rail.id + " sample must validate");
  }
  assert.equal(getRail("usdc:base").badge, "1:1 USD → USDC on Base");
  assert.equal(getRail("usdt:trc20").badge, "1:1 USD → USDT on TRC-20");
  assert.equal(getRail("kas:kaspa").badge, "Direct KAS");
  assert.equal(getRail("kas:kaspa").direct, true);
  assert.equal(isSettlementRailId("usdc:ethereum"), false);
  assert.equal(isSettlementRailId("__proto__"), false);
});

test("EVM addresses: format and EIP-55 checksum", () => {
  assert.equal(isEvmAddress("0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d"), true);
  assert.equal(isEvmAddress("0x8080ba8a09d295db21441702c4e4b06ef4cab20d"), true);
  assert.equal(isEvmAddress("0x8080BA8A09D295DB21441702C4E4B06EF4CAB20D"), true);
  assert.equal(isEvmAddress("0x8080ba8A09D295Db21441702c4e4b06EF4CAB20D"), false, "bad checksum");
  assert.equal(isEvmAddress("0x8080ba8A09D295Db21441702c4e4b06EF4CAB2"), false);
  assert.equal(isEvmAddress("8080ba8A09D295Db21441702c4e4b06EF4CAB20d"), false);
  assert.equal(isEvmAddress("0xZZ80ba8A09D295Db21441702c4e4b06EF4CAB20d"), false);
});

test("Solana addresses decode to 32 bytes", () => {
  assert.equal(isSolanaAddress("6y9WQFUm2kgBJ5JUr8ZVr63EbNLEbR6wVjHuqVciNkgs"), true);
  assert.equal(isSolanaAddress("11111111111111111111111111111111"), true);
  assert.equal(isSolanaAddress("6y9WQFUm2kgBJ5JUr8ZVr63EbNLEbR6wVjHuqVciNkg0"), false, "0 is not base58");
  assert.equal(isSolanaAddress("6y9WQFUm2kgBJ5JUr8ZVr63EbNL"), false);
  assert.equal(base58Decode("0OIl"), null);
});

test("TRON addresses: T prefix and base58check", () => {
  assert.equal(isTronAddress("TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY"), true);
  assert.equal(isTronAddress("TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLZ"), false, "checksum");
  assert.equal(isTronAddress("APVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY"), false);
  assert.equal(isTronAddress("TPVYRBxpCP1o6aAzYsBphfKDC3xDknvc"), false);
});

test("Kaspa testnet addresses: prefix and checksum", () => {
  const good = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";
  assert.equal(isKaspaTestnetAddress(good), true);
  assert.equal(isKaspaTestnetAddress("kaspatest:qpp4pfqlztd9phu9smstamuydskst3ahdah7gdl70jqnfpn5glf36wp0u4dzn"), true);
  assert.equal(isKaspaTestnetAddress(good.slice(0, -1) + "6"), false, "checksum");
  assert.equal(isKaspaTestnetAddress(good.replace("kaspatest:", "kaspa:")), false);
  assert.equal(isKaspaTestnetAddress(good.toUpperCase()), false);
  const mainnet = validateSettlementAddress("kas:kaspa", "kaspa:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5");
  assert.equal(mainnet.ok, false);
  assert.match(mainnet.ok ? "" : mainnet.error, /testnet-10 only/);
});

test("validateSettlementAddress rejects cross-rail addresses", () => {
  assert.equal(validateSettlementAddress("usdt:trc20", "0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d").ok, false);
  assert.equal(validateSettlementAddress("usdc:base", "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY").ok, false);
  assert.equal(validateSettlementAddress("usdc:solana", "").ok, false);
  assert.equal(validateSettlementAddress("usdc:solana", 42).ok, false);
  const trimmed = validateSettlementAddress("usdc:base", "  0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d  ");
  assert.equal(trimmed.ok && trimmed.value, "0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d");
});

const GOOD_PRICES = [
  ["4.99", 499, "4.99"],
  ["$29.00", 2900, "29.00"],
  ["149", 14900, "149.00"],
  ["$1,299.50", 129950, "1299.50"],
  ["USD 4.99", 499, "4.99"],
  ["4.99 USD", 499, "4.99"],
  ["US$ 10", 1000, "10.00"],
  [" $ 7.5 ", 750, "7.50"],
  ["0.01", 1, "0.01"],
  [29, 2900, "29.00"],
  [4.99, 499, "4.99"],
  ["100000", 10000000, "100000.00"],
];
const BAD_PRICES = [
  "NaN", "Infinity", "-Infinity", "-5", "$-5.00", "-$5.00", "0", "0.00", "$0", "1e3", "29.999", "29.", ".99", "1,29.00",
  "12,3456", "€29", "29 EUR", "abc", "", "   ", "$$29", "100000.01", "99999999", "0x1A", "29.00.00", "１２", null, undefined,
  Number.NaN, Number.POSITIVE_INFINITY, -1, 0, 1e21, {}, [], true,
];

test("parseUsdPrice accepts well-formed USD amounts", () => {
  for (const [input, cents, amount] of GOOD_PRICES) {
    const r = parseUsdPrice(input);
    assert.equal(r.ok, true, "should accept " + JSON.stringify(input));
    assert.equal(r.ok && r.value.cents, cents);
    assert.equal(r.ok && r.value.amountUsd, amount);
  }
  const big = parseUsdPrice("1,299.50");
  assert.equal(big.ok && big.value.display, "$1,299.50");
});

test("parseUsdPrice rejects NaN, negative, zero, Infinity, malformed and unreasonable values", () => {
  for (const input of BAD_PRICES) {
    assert.equal(parseUsdPrice(input).ok, false, "should reject " + String(input));
  }
});

test("session id validator blocks traversal and odd characters", () => {
  assert.equal(isValidSessionId("ps_8f3a9c2b1d4e"), true);
  assert.equal(isValidSessionId("demo_0123456789abcdef01234567"), true);
  for (const bad of ["", "short", "../../etc/passwd", "ps_abc/../x", "ps_abc%2F..", "ps abc defgh", "ps_abc.def.ghi", "_leadingunderscore", "a".repeat(81), null, 12345678]) {
    assert.equal(isValidSessionId(bad), false, "should reject " + String(bad));
  }
});

test("TN10 txid validator: 64 lowercase hex only", () => {
  assert.equal(isValidTn10Txid("7beab60d8cf21002ba12e85255ec93cf24c3c7c8f3e5a2d3dc84016da8e79170"), true);
  assert.equal(isValidTn10Txid("7BEAB60D8CF21002BA12E85255EC93CF24C3C7C8F3E5A2D3DC84016DA8E79170"), false);
  assert.equal(isValidTn10Txid("7beab60d8cf21002ba12e85255ec93cf24c3c7c8f3e5a2d3dc84016da8e7917"), false);
  assert.equal(isValidTn10Txid("7beab60d8cf21002ba12e85255ec93cf24c3c7c8f3e5a2d3dc84016da8e79170 "), false);
  assert.equal(isValidTn10Txid("g".repeat(64)), false);
});

test("checkCreateSessionRequest whitelists and normalises the body", () => {
  const r = checkCreateSessionRequest({
    merchant: "  Demo\u0000 Store ",
    item: "T-shirt",
    amount_usd: "$29",
    settlement: "usdt:trc20",
    settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
    mode: "testnet",
    extra: "dropped",
  });
  assert.equal(r.ok, true);
  assert.deepEqual(r.ok && r.value, {
    merchant: "Demo Store",
    item: "T-shirt",
    amount_usd: "29.00",
    settlement: "usdt:trc20",
    settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
    mode: "testnet",
  });
  const base = { merchant: "M", item: "I", amount_usd: "1", settlement: "usdc:base", settlement_address: getRail("usdc:base").sampleAddress };
  assert.equal(checkCreateSessionRequest(base).ok, true);
  assert.equal(checkCreateSessionRequest({ ...base, mode: "mainnet" }).ok, false);
  assert.equal(checkCreateSessionRequest({ ...base, amount_usd: "-1" }).ok, false);
  assert.equal(checkCreateSessionRequest({ ...base, settlement: "btc:bitcoin" }).ok, false);
  assert.equal(checkCreateSessionRequest({ ...base, settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" }).ok, false);
  assert.equal(checkCreateSessionRequest({ ...base, merchant: "x".repeat(81) }).ok, false);
  assert.equal(checkCreateSessionRequest([]).ok, false);
  assert.equal(checkCreateSessionRequest(null).ok, false);
});

test("checkConfirmRequest accepts exactly one of txid or simulate", () => {
  const txid = "a".repeat(64);
  assert.deepEqual(checkConfirmRequest({ txid }), { ok: true, value: { txid } });
  assert.deepEqual(checkConfirmRequest({ simulate: true }), { ok: true, value: { simulate: true } });
  assert.equal(checkConfirmRequest({ txid, simulate: true }).ok, false);
  assert.equal(checkConfirmRequest({ txid: "A".repeat(64) }).ok, false);
  assert.equal(checkConfirmRequest({ simulate: "yes" }).ok, false);
  assert.equal(checkConfirmRequest({}).ok, false);
});

test("progress steps and receipt helpers", () => {
  assert.deepEqual(PAY_STEPS.map((s) => s.label), ["Pay KAS on L1", "L1 Verified", "1:1 USD Payout Routed", "kasgate-receipt-v1 Issued"]);
  assert.equal(completedSteps("awaiting_payment"), 0);
  assert.equal(completedSteps("l1_verified"), 1);
  assert.equal(completedSteps("payout_routed"), 2);
  assert.equal(completedSteps("receipt_issued"), 4);
  assert.equal(canonicalJson({ b: 1, a: [true, null, "x"], c: { z: 1, y: 2 } }), '{"a":[true,null,"x"],"b":1,"c":{"y":2,"z":1}}');
  const receipt = {
    scheme: "kasgate-receipt-v1",
    payment_kind: "pay",
    key_id: "a".repeat(64),
    network: "kaspa:testnet-10",
    session_id: "ps_0123456789ab",
    merchant: "Demo",
    item: "Sticker",
    amount_usd: "4.99",
    amount_sompi: "6237500000",
    kas_usd_rate: "0.08",
    settlement: "usdc:base",
    settlement_address: getRail("usdc:base").sampleAddress,
    deposit_address: getRail("kas:kaspa").sampleAddress,
    payout_status: "routed",
    txid: "b".repeat(64),
    settled_at: "2026-12-11T10:00:00.000Z",
    gateway_signature: "c".repeat(128),
  };
  assert.equal(isPayReceiptV1(receipt), true);
  assert.equal(isPayReceiptV1({ ...receipt, scheme: "other" }), false);
  assert.equal(isPayReceiptV1({ ...receipt, txid: "B".repeat(64) }), false);
  assert.equal(isPayReceiptV1({ ...receipt, gateway_signature: "zz" }), false);
  assert.equal(isPayReceiptV1({ ...receipt, gateway_signature: null, demo: true }), true);
  const payload = receiptSignedPayload({ ...receipt, demo: true });
  assert.ok(!payload.includes("gateway_signature") && !payload.includes('"demo"'));
  assert.ok(payload.startsWith('{"amount_sompi":"6237500000","amount_usd":"4.99"'));
});

test("quoteSompi rounds up and rejects bad rates", () => {
  assert.equal(quoteSompi(100, "0.08"), 1_250_000_000n);
  assert.equal(quoteSompi(499, "0.08"), 6_237_500_000n);
  assert.equal(quoteSompi(1, "0.03"), 33_333_334n);
  assert.equal(quoteSompi(100, "0"), null);
  assert.equal(quoteSompi(100, "-1"), null);
  assert.equal(quoteSompi(100, "abc"), null);
  assert.equal(quoteSompi(0, "0.08"), null);
});

test("embed snippet uses the canonical script URL and escapes attributes", () => {
  assert.equal(KASGATE_PAY_SCRIPT_URL, "https://kasgate.dagvault.io/pay/v1/auto.js");
  const snippet = buildEmbedSnippet({ merchant: 'Bob "<Shop>" & Co', settlement: "usdc:base", address: getRail("usdc:base").sampleAddress });
  assert.ok(snippet.startsWith('<script src="https://kasgate.dagvault.io/pay/v1/auto.js" '));
  assert.ok(snippet.includes('data-merchant="Bob &quot;&lt;Shop&gt;&quot; &amp; Co"'));
  assert.ok(snippet.includes('data-settlement="usdc:base"'));
  assert.ok(snippet.includes('data-mode="testnet" async><\/script>'));
  assert.ok(!snippet.includes("js.kasgate.io"));
});

function loadAutoJs() {
  const window = {};
  const document = {
    readyState: "loading",
    currentScript: null,
    title: "Test",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const context = vm.createContext({ window, document, URL, console, setTimeout, clearTimeout, BigInt, Uint8Array });
  vm.runInContext(KASGATE_PAY_AUTO_JS, context);
  return window.KasGatePay;
}

test("auto.js is valid zero-dependency JS that never builds HTML from strings", () => {
  assert.doesNotThrow(() => new Function(KASGATE_PAY_AUTO_JS));
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(/.test(KASGATE_PAY_AUTO_JS));
  assert.ok(!/\bimport\b|\brequire\(/.test(KASGATE_PAY_AUTO_JS));
  assert.ok(!KASGATE_PAY_AUTO_JS.includes("js.kasgate.io"));
  for (const id of RAIL_IDS) assert.ok(KASGATE_PAY_AUTO_JS.includes('"' + id + '"'), id);
  for (const step of PAY_STEPS) assert.ok(KASGATE_PAY_AUTO_JS.includes(step.label), step.label);
  for (const sel of ["[data-kasgate-price]", '[itemprop=\\"price\\"]', ".kasgate-price", "[data-price]", ".price"]) {
    assert.ok(KASGATE_PAY_AUTO_JS.includes(sel), sel);
  }
  assert.ok(KASGATE_PAY_AUTO_JS.includes("kasgate-pay:receipt"));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("Simulate TN10 Payment"));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("Pay with KasGate Pay"));
});

test("auto.js exposes window.KasGatePay and matches the library price parser and address checks", () => {
  const api = loadAutoJs();
  assert.equal(api.version, "1.0.0");
  assert.equal(typeof api.openCheckout, "function");
  assert.equal(typeof api.scan, "function");
  for (const [input] of GOOD_PRICES) {
    const lib = parseUsdPrice(input);
    const js = api.parsePrice(input);
    assert.ok(lib.ok && js, "both accept " + JSON.stringify(input));
    assert.equal(js.cents, lib.value.cents);
    assert.equal(js.amount, lib.value.amountUsd);
  }
  for (const input of BAD_PRICES) assert.equal(api.parsePrice(input), null, "auto.js rejects " + String(input));
  for (const rail of SETTLEMENT_RAILS) {
    assert.equal(api.validateAddress(rail.id, rail.sampleAddress), true, rail.id);
  }
  assert.equal(api.validateAddress("usdc:base", "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY"), false);
  assert.equal(api.validateAddress("kas:kaspa", getRail("kas:kaspa").sampleAddress.slice(0, -1) + "6"), false);
  assert.equal(api.validateAddress("nope", "x"), false);
  assert.throws(() => api.openCheckout({ amount: "-1" }));
});
