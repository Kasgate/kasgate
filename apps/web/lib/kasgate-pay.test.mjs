import assert from "node:assert/strict";
import test from "node:test";
import { createHash } from "node:crypto";
import vm from "node:vm";
import {
  KASGATE_PAY_DEMO_RECEIPT_EVENT,
  parseUsdPriceText,
  paySessionMatchesRequest,
  resolveDisplayedPrice,
  assetChainToRail,
  base58Decode,
  buildEmbedSnippet,
  canonicalJson,
  checkConfirmRequest,
  checkCreateSessionRequest,
  completedSteps,
  getRail,
  isEvmAddress,
  isKaspaTestnetAddress,
  isKasgateReceiptV1,
  isValidMerchantId,
  isSettlementRailId,
  isSolanaAddress,
  isTronAddress,
  isValidSessionId,
  isValidTn10Txid,
  KASGATE_PAY_SCRIPT_URL,
  merchantIdFromName,
  PAY_STEPS,
  parseUsdPrice,
  payReceiptRequestSha256,
  payReceiptResponseSha256,
  quoteSompi,
  railToAssetChain,
  receiptSignedPayload,
  sandboxRef,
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
  ["10000", 1000000, "10000.00"],
  ["$9,999.99", 999999, "9999.99"],
];
const BAD_PRICES = [
  "NaN", "Infinity", "-Infinity", "-5", "$-5.00", "-$5.00", "0", "0.00", "$0", "1e3", "29.999", "29.", ".99", "1,29.00",
  "12,3456", "€29", "29 EUR", "abc", "", "   ", "$$29", "10000.01", "100000", "99999999", "0x1A", "29.00.00", "１２", null, undefined,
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

test("session id validator matches the gateway's pay_<32 hex> ids and blocks traversal", () => {
  assert.equal(isValidSessionId("pay_" + "0123456789abcdef".repeat(2)), true);
  for (const bad of ["", "pay_", "pay_" + "A".repeat(32), "pay_" + "a".repeat(31), "pay_" + "a".repeat(33), "../../etc/passwd", "pay_" + "a".repeat(28) + "%2F..", "pay_" + "a".repeat(29) + "/..", "ps_abcdef12345", null, 12345678]) {
    assert.equal(isValidSessionId(bad), false, "should reject " + String(bad));
  }
});

test("TN10 txid validator: 64 lowercase hex only", () => {
  assert.equal(isValidTn10Txid("1b5f2c0f1d2e7585cb50569124c33657c34784b396bdce555453b1e6b004d3ff"), true);
  assert.equal(isValidTn10Txid("7BEAB60D8CF21002BA12E85255EC93CF24C3C7C8F3E5A2D3DC84016DA8E79170"), false);
  assert.equal(isValidTn10Txid("7beab60d8cf21002ba12e85255ec93cf24c3c7c8f3e5a2d3dc84016da8e7917"), false);
  assert.equal(isValidTn10Txid("1b5f2c0f1d2e7585cb50569124c33657c34784b396bdce555453b1e6b004d3ff "), false);
  assert.equal(isValidTn10Txid("g".repeat(64)), false);
});

test("rail ids map to the gateway's settlement_asset / settlement_chain", () => {
  assert.deepEqual(railToAssetChain("usdt:trc20"), { settlement_asset: "USDT", settlement_chain: "trc20" });
  assert.deepEqual(railToAssetChain("kas:kaspa"), { settlement_asset: "KAS", settlement_chain: "kaspa" });
  assert.equal(assetChainToRail("USDC", "base"), "usdc:base");
  assert.equal(assetChainToRail("USDC", "ethereum"), null);
  for (const id of RAIL_IDS) {
    const pair = railToAssetChain(id);
    assert.equal(assetChainToRail(pair.settlement_asset, pair.settlement_chain), id);
  }
});

test("merchant ids follow the gateway pattern", () => {
  assert.equal(isValidMerchantId("demo-store"), true);
  assert.equal(isValidMerchantId("-bad"), false);
  assert.equal(merchantIdFromName("KasGate Demo Store"), "KasGate-Demo-Store");
  assert.equal(merchantIdFromName("Bob's <Shop>!"), "Bob-s-Shop");
  assert.equal(merchantIdFromName("!!!"), "merchant");
  assert.equal(merchantIdFromName("x".repeat(300)).length, 128);
});

test("checkCreateSessionRequest enforces the gateway CreateSessionRequest shape", () => {
  const base = {
    merchant_id: "demo-store",
    item_name: "T-shirt",
    amount_usd: "29.00",
    settlement_asset: "usdc",
    settlement_chain: "base",
    settlement_address: "0x17c84a8830744d0e437ec040b8E0af076e8EABD3",
    origin_url: "https://shop.example/products/tee",
    demo: true,
  };
  const r = checkCreateSessionRequest({ ...base, extra: "dropped" });
  assert.equal(r.ok, true);
  assert.deepEqual(r.ok && r.value, { ...base, settlement_asset: "USDC", settlement_chain: "base" });
  assert.equal(checkCreateSessionRequest({ ...base, demo: undefined }).ok && checkCreateSessionRequest({ ...base, demo: undefined }).value.demo, false);
  for (const bad of [
    { merchant_id: "bad id" },
    { merchant_id: undefined },
    { amount_usd: "$29" },
    { amount_usd: "29.999" },
    { amount_usd: "-1" },
    { amount_usd: 29 },
    { amount_usd: "10000.01" },
    { amount_usd: "0.49", demo: true },
    { amount_usd: "250.01", demo: true },
    { settlement_chain: "ethereum" },
    { settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" },
    { settlement_address: " TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" },
    { settlement_asset: "USDT", settlement_chain: "trc20", settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" },
    { item_name: "bad\u0000name" },
    { item_name: "x".repeat(201) },
    { sku: "bad sku" },
    { origin_url: "javascript:alert(1)" },
    { origin_url: "https://a b" },
    { demo: "yes" },
  ]) {
    assert.equal(checkCreateSessionRequest({ ...base, ...bad }).ok, false, JSON.stringify(bad));
  }
  assert.equal(checkCreateSessionRequest({ ...base, amount_usd: "10000.00", demo: false }).ok, true);
  assert.equal(checkCreateSessionRequest([]).ok, false);
  assert.equal(checkCreateSessionRequest(null).ok, false);
});

test("checkConfirmRequest accepts exactly one of txid or sandbox_simulate", () => {
  const txid = "a".repeat(64);
  assert.deepEqual(checkConfirmRequest({ txid }), { ok: true, value: { txid } });
  assert.deepEqual(checkConfirmRequest({ sandbox_simulate: true }), { ok: true, value: { sandbox_simulate: true } });
  assert.equal(checkConfirmRequest({ txid, sandbox_simulate: true }).ok, false);
  assert.equal(checkConfirmRequest({ txid: "A".repeat(64) }).ok, false);
  assert.equal(checkConfirmRequest({ sandbox_simulate: false }).ok, false);
  assert.equal(checkConfirmRequest({ simulate: true }).ok, false);
  assert.equal(checkConfirmRequest({}).ok, false);
});

const SESSION = {
  amount_usd: "29.00",
  deposit_address: "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk",
  merchant_id: "demo-store",
  network: "kaspa:testnet-10",
  quoted_sompi: "29000000000",
  session_id: "pay_" + "0123456789abcdef".repeat(2),
  settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
  settlement_asset: "USDT",
  settlement_chain: "trc20",
};
const PAYOUT = {
  router: "tn10-sandbox-bridge",
  mode: "swap_bridge_1to1_usd",
  network: "kaspa:testnet-10",
  payout_asset: "USDT",
  payout_chain: "trc20",
  payout_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
  payout_amount_usd: "29.00",
  payout_amount_sompi: null,
  payout_tx_ref: "d".repeat(64),
  status: "simulated_settled",
};
const nodeSha = (s) => createHash("sha256").update(s, "utf8").digest("hex");

test("progress steps and receipt helpers", () => {
  assert.deepEqual(PAY_STEPS.map((s) => s.label), ["Waiting for payment", "Confirming on Kaspa", "Settling payout", "Paid"]);
  assert.equal(completedSteps({ status: "pending", payout: null, receipt: null }), 0);
  assert.equal(completedSteps({ status: "settled", payout: PAYOUT, receipt: null }), 3);
  assert.equal(completedSteps({ status: "settled", payout: PAYOUT, receipt: {} }), 4);
  assert.equal(canonicalJson({ b: 1, a: [true, null, "x"], c: { z: 1, y: 2 } }), '{"a":[true,null,"x"],"b":1,"c":{"y":2,"z":1}}');

  // request_sha256 = sha256(JCS(quote)) with quoted_sompi as a JSON integer, exactly as the gateway hashes it.
  const quoteJcs =
    '{"amount_usd":"29.00","deposit_address":"' + SESSION.deposit_address + '","merchant_id":"demo-store","network":"kaspa:testnet-10",' +
    '"quoted_sompi":29000000000,"session_id":"' + SESSION.session_id + '","settlement_address":"' + SESSION.settlement_address + '",' +
    '"settlement_asset":"USDT","settlement_chain":"trc20"}';
  assert.equal(payReceiptRequestSha256(SESSION), nodeSha(quoteJcs));
  assert.equal(payReceiptRequestSha256({ ...SESSION, quoted_sompi: 29000000000 }), nodeSha(quoteJcs));
  assert.equal(payReceiptResponseSha256({ ...PAYOUT, payout_amount_sompi: "5" }), payReceiptResponseSha256({ ...PAYOUT, payout_amount_sompi: 5 }));
  assert.ok(payReceiptResponseSha256(PAYOUT).length === 64);
  assert.equal(sandboxRef(SESSION.session_id), nodeSha("kasgate-pay-sandbox-v1\n" + SESSION.session_id));

  const receipt = {
    endpoint_slug: "pay-sandbox/demo-store",
    key_id: "a".repeat(64),
    request_sha256: payReceiptRequestSha256(SESSION),
    response_sha256: payReceiptResponseSha256(PAYOUT),
    response_status: 200,
    scheme: "kasgate-receipt-v1",
    settled_at: "2026-12-11T10:00:00.000Z",
    txid: sandboxRef(SESSION.session_id),
    gateway_signature: "c".repeat(128),
  };
  assert.equal(isKasgateReceiptV1(receipt), true);
  assert.equal(isKasgateReceiptV1({ ...receipt, scheme: "other" }), false);
  assert.equal(isKasgateReceiptV1({ ...receipt, endpoint_slug: "kas-price" }), false);
  assert.equal(isKasgateReceiptV1({ ...receipt, txid: "B".repeat(64) }), false);
  assert.equal(isKasgateReceiptV1({ ...receipt, gateway_signature: null }), false, "only demo receipts may be unsigned");
  assert.equal(isKasgateReceiptV1({ ...receipt, gateway_signature: null, key_id: "demo-unsigned", demo: true }), true);
  const payload = receiptSignedPayload({ ...receipt, demo: true });
  assert.ok(!payload.includes("gateway_signature") && !payload.includes('"demo"'));
  assert.ok(payload.startsWith('{"endpoint_slug":"pay-sandbox/demo-store","key_id":'));
});

test("quoteSompi rounds up and rejects bad rates", () => {
  assert.equal(quoteSompi(100, "0.08"), 1_250_000_000n);
  assert.equal(quoteSompi(2900, "0.10000000"), 29_000_000_000n);
  assert.equal(quoteSompi(499, "0.08"), 6_237_500_000n);
  assert.equal(quoteSompi(1, "0.03"), 33_333_334n);
  assert.equal(quoteSompi(100, "0"), null);
  assert.equal(quoteSompi(100, "-1"), null);
  assert.equal(quoteSompi(100, "abc"), null);
  assert.equal(quoteSompi(0, "0.08"), null);
});

test("embed snippet uses the canonical script URL and escapes attributes", () => {
  assert.equal(KASGATE_PAY_SCRIPT_URL, "https://testnet.kasgate.app/pay/v1/auto.js");
  const snippet = buildEmbedSnippet({ merchant: 'Bob "<Shop>" & Co', settlement: "usdc:base", address: getRail("usdc:base").sampleAddress });
  assert.ok(snippet.startsWith('<script src="https://testnet.kasgate.app/pay/v1/auto.js" '));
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
  const context = vm.createContext({ window, document, URL, console, setTimeout, clearTimeout, BigInt, Uint8Array, unescape, encodeURIComponent });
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
  assert.ok(KASGATE_PAY_AUTO_JS.includes('var PRICE_SELECTORS = ["[data-kasgate-price]", "[itemprop=\\"price\\"]", ".kasgate-price"];'));
  assert.ok(!/PRICE_SELECTORS = [^;]*(\[data-price\]|"\.price")/.test(KASGATE_PAY_AUTO_JS), "generic selectors are not scanned");
  assert.ok(KASGATE_PAY_AUTO_JS.includes("kasgate-pay:receipt"));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("kasgate-pay:demo-receipt"));
  assert.ok(KASGATE_PAY_AUTO_JS.includes("Checkout unavailable, try again"));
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
  for (const s of ["", "abc", "kasgate-pay-sandbox-v1\n" + SESSION.session_id, "héllo wörld ✓ 🚀", "x".repeat(1000)]) {
    assert.equal(api.sha256Hex(s), nodeSha(s), "sha256 parity for length " + s.length);
  }
});

const BAD_PRICE_TEXT = ["$1e3", "1e3", "€29 / $31", "$31 / €29", "£29", "¥2900", "₫29", "From $1,000.00", "from $29", "$29 - $39", "$29.00 $31.00",
  "Price: $29.00", "Now $29", "$29.00 each", "29.00 EUR", "abc$29", "$29abc", "$-5.00", "-$5.00", "$$29", "＄29", "", "  "];
const GOOD_PRICE_TEXT = [["$29.00", 2900], ["$1,000.00", 100000], [" $4.99 ", 499], ["USD 4.99", 499], ["4.99 USD", 499], ["US$ 10", 1000], ["149", 14900], ["$\u00a0149.00", 14900]];

test("visible price text: only clean standalone USD amounts (L3)", () => {
  for (const t of BAD_PRICE_TEXT) assert.equal(parseUsdPriceText(t).ok, false, "rejects " + JSON.stringify(t));
  for (const [t, cents] of GOOD_PRICE_TEXT) {
    const r = parseUsdPriceText(t);
    assert.ok(r.ok, "accepts " + JSON.stringify(t));
    assert.equal(r.value.cents, cents);
  }
});

const PRICE_PAIRS = [
  // [attribute, visible text, expected cents or null]
  ["29.00", "$29.00", 2900],
  ["29", "$29.00", 2900],
  ["29.00", "", 2900],
  ["29.00", "Sale!", 2900],
  ["29.00", "$31.00", null],
  ["4.99", "$4.98", null],
  ["1.00", "$100", null],
  ["bad", "$29.00", null],
  [null, "$29.00", 2900],
  [null, "From $29.00", null],
  [null, "€29 / $31", null],
  ["", "$1e3", null],
];

test("price attribute and visible text must agree (M2)", () => {
  for (const [attr, text, cents] of PRICE_PAIRS) {
    const r = resolveDisplayedPrice(attr, text);
    if (cents === null) assert.equal(r.ok, false, JSON.stringify([attr, text]));
    else {
      assert.ok(r.ok, JSON.stringify([attr, text]));
      assert.equal(r.value.cents, cents);
    }
  }
});

const MATCH_SESSION = {
  session_id: "pay_" + "ab".repeat(16),
  status: "pending",
  network: "kaspa:testnet-10",
  amount_usd: "29.00",
  settlement_asset: "USDC",
  settlement_chain: "base",
  settlement_address: "0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d",
  deposit_address: getRail("kas:kaspa").sampleAddress,
};
const MATCH_EXPECTED = { amountUsd: "29.00", railId: "usdc:base", address: "0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d" };
const SESSION_CASES = [
  [{}, {}, true],
  [{ settlement_address: "0x8080BA8A09D295DB21441702C4E4B06EF4CAB20D" }, {}, true],
  [{ amount_usd: "29" }, {}, true],
  [{ session_id: "pay_../../x" }, {}, false],
  [{ session_id: "PAY_" + "ab".repeat(16) }, {}, false],
  [{ deposit_address: "kaspa:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5" }, {}, false],
  [{ amount_usd: "29.01" }, {}, false],
  [{ amount_usd: "2.90" }, {}, false],
  [{ settlement_address: "0x17c84a8830744d0e437ec040b8E0af076e8EABD3" }, {}, false],
  [{ settlement_chain: "solana" }, {}, false],
  [{ network: "kaspa:mainnet" }, {}, false],
  [{ status: "expired" }, {}, false],
  [{}, { sessionId: "pay_" + "cd".repeat(16) }, false],
  [{ settlement_asset: "USDT", settlement_chain: "trc20", settlement_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" },
    { railId: "usdt:trc20", address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" }, true],
  [{ settlement_asset: "USDT", settlement_chain: "trc20", settlement_address: "tpvyrbxpcp1o6aazysbphfkdc3xdknvcly" },
    { railId: "usdt:trc20", address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" }, false],
];

test("sessions are cross-checked against the requested order (L2)", () => {
  for (const [patch, exp, want] of SESSION_CASES) {
    assert.equal(paySessionMatchesRequest({ ...MATCH_SESSION, ...patch }, { ...MATCH_EXPECTED, ...exp }), want, JSON.stringify(patch));
  }
  assert.equal(paySessionMatchesRequest(null, MATCH_EXPECTED), false);
  assert.equal(KASGATE_PAY_DEMO_RECEIPT_EVENT, "kasgate-pay:demo-receipt");
});

test("auto.js matches the library on price text, attribute/text agreement and session cross-checks", () => {
  const api = loadAutoJs();
  for (const t of BAD_PRICE_TEXT) assert.equal(api.checkPrice(null, t), null, "auto.js rejects " + JSON.stringify(t));
  for (const [t, cents] of GOOD_PRICE_TEXT) assert.equal(api.checkPrice(null, t).cents, cents, "auto.js accepts " + JSON.stringify(t));
  for (const [attr, text, cents] of PRICE_PAIRS) {
    const js = api.checkPrice(attr, text);
    assert.equal(js === null ? null : js.cents, cents, "auto.js " + JSON.stringify([attr, text]));
  }
  for (const [patch, exp, want] of SESSION_CASES) {
    const e = { ...MATCH_EXPECTED, ...exp };
    const js = api.checkSession({ ...MATCH_SESSION, ...patch }, { amount: e.amountUsd, settlement: e.railId, address: e.address, sessionId: e.sessionId });
    assert.equal(js, want, "auto.js " + JSON.stringify(patch));
  }
});

// ---------------------------------------------------------------- /pay demo stablecoin lock (fake DOM)
// ---------------------------------------------------------------- auto.js (vm + fake DOM)

class FakeNode {
  constructor(text) {
    this._text = text;
    this.parentNode = null;
  }
  get textContent() {
    return this._text;
  }
}
class FakeEl {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this._text = "";
    this.listeners = {};
    this.className = "";
    this.parentNode = null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  insertBefore(c) { return this.appendChild(c); }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); c.parentNode = null; return c; }
  get firstChild() { return this.children[0] ?? null; }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  removeEventListener() {}
  attachShadow() { this.shadow = new FakeEl("#shadow-root"); return this.shadow; }
  focus() {}
  scrollIntoView() {}
  click() { for (const f of this.listeners.click ?? []) f({ preventDefault() {}, stopPropagation() {}, target: this }); }
  closest() { return null; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}
function findAll(node, pred, out = []) {
  if (!node || !(node instanceof FakeEl)) return out;
  if (pred(node)) out.push(node);
  for (const c of node.children) findAll(c, pred, out);
  if (node.shadow) findAll(node.shadow, pred, out);
  return out;
}
const byAttr = (root, name) => findAll(root, (n) => n.hasAttribute(name))[0];


function loadCheckoutJs(responder, attrs = {}, origin = "https://shop.example") {
  const script = new FakeEl("script");
  script.src = "https://kasgate.test/pay/v1/auto.js";
  script.setAttribute("src", script.src);
  script.setAttribute("data-merchant", "Demo Store");
  script.setAttribute("data-merchant-id", "demo-store");
  script.setAttribute("data-settlement", "usdc:base");
  script.setAttribute("data-address", EVM);
  script.setAttribute("data-api-base", "https://kasgate.test");
  // A merchant site (cross-origin) must connect its own stablecoin endpoint; pass "data-stablecoin-endpoint": null to omit it.
  if (!("data-stablecoin-endpoint" in attrs)) script.setAttribute("data-stablecoin-endpoint", "https://kasgate.test/api/pay/stablecoin");
  for (const [k, v] of Object.entries(attrs)) if (v !== null) script.setAttribute(k, v);
  const body = new FakeEl("body");
  const events = [];
  const calls = [];
  const document = {
    readyState: "complete", currentScript: script, title: "Shop", body, documentElement: { style: {} }, activeElement: null,
    createElement: (t) => new FakeEl(t), createElementNS: (ns, t) => { const e = new FakeEl(t); e.ns = ns; return e; }, createTextNode: (s) => new FakeNode(String(s)),
    addEventListener() {}, removeEventListener() {}, querySelectorAll: () => [],
  };
  const window = {
    location: { protocol: "https:", origin, pathname: "/p", href: origin + "/p" },
    crypto: globalThis.crypto, console: { warn() {}, log() {} }, dispatchEvent: (e) => events.push(e),
  };
  async function fetch(url, init) {
    const path = String(url).replace("https://kasgate.test", "");
    const reqBody = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ path, method: init.method, body: reqBody, credentials: init.credentials, redirect: init.redirect });
    const [status, data] = responder(path, reqBody, init.method);
    return { ok: status >= 200 && status < 300, status, text: async () => JSON.stringify(data) };
  }
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
  const context = vm.createContext({
    window, document, URL, console, setTimeout, clearTimeout, setInterval, clearInterval, BigInt, Uint8Array, unescape, encodeURIComponent,
    fetch, AbortController, CustomEvent, navigator: {}, Blob,
  });
  vm.runInContext(KASGATE_PAY_AUTO_JS, context);
  return { api: window.KasGatePay, body, events, calls };
}
const DEMO_PAY_CONFIG = { network: "kaspa:testnet-10", sandbox_enabled: true, script_url: "x", kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle", supported_rails: ["usdc:base"] };
function paySession(reqBody, demo) {
  const now = Date.now();
  return {
    session_id: SID, status: "pending", network: "kaspa:testnet-10", merchant_id: reqBody.merchant_id, item_name: reqBody.item_name, sku: null, origin_url: null,
    amount_usd: reqBody.amount_usd, quoted_sompi: 49990000000, kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle", settlement_asset: "USDC",
    settlement_chain: "base", settlement_address: EVM, rail: "USDC on base", deposit_address: DEPOSIT, demo, created_at: new Date(now).toISOString(),
    expires_at: new Date(now + 900000).toISOString(), settled_at: null, settlement_kind: null, txid: null, payout: null, receipt: null,
    order_id: null, invoice_id: null, line_items: null, rate_locked_at: new Date(now).toISOString(), rate_expires_at: new Date(now + 900000).toISOString(),
    rate_lock_seconds: 900, reconciliation_status: "pending",
  };
}
const sheetOf = (body) => findAll(body, (n) => n.hasAttribute("data-kasgate-pay-sheet"))[0];
const railBtn = (root, id) => findAll(root, (n) => n.getAttribute("data-kasgate-rail") === id)[0];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const SID = "pay_" + "0123456789abcdef".repeat(2);
const EVM = getRail("usdc:base").sampleAddress;
const TRON = getRail("usdt:trc20").sampleAddress;
const BUYER = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";
const DEPOSIT = "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk";
const TREASURY = "kaspatest:qpp4pfqlztd9phu9smstamuydskst3ahdah7gdl70jqnfpn5glf36wp0u4dzn";
const SETTLEMENT_ID = "3f2b8c1e-6d4a-4b7e-9c21-5a8f0e7d6c4b";
const X = 50_241_206_031n;
const F = 753_618_091n;
const STABLE_CONFIG = {
  enabled: true, network: "kaspa:testnet-10", provider_mode: "mock", rails: ["base:usdc", "tron:usdt"], fee_bearer: "buyer",
  platform_fee_bps: 150, platform_fee_min_sompi: 20000000, partner_commission_bps: 0, max_spread_bps: 200,
  beta_max_checkout_usd: "250", beta_daily_merchant_cap_usd: "2500", beta_daily_global_cap_usd: "10000",
};
const STABLE_QUOTE = {
  provider: "mock", rail: "base:usdc", fee_bearer: "buyer", merchant_payout_usd: "49.990000", swap_input_sompi: Number(X), protocol_fee_sompi: Number(F),
  total_buyer_sompi: Number(X + F), implied_kas_usd: "0.0995", oracle_kas_usd: "0.1", oracle_sources_used: 3, oracle_dispersion_bps: 4, spread_bps: 50,
  partner_commission_bps: 0, min_amount_kas: "5", max_amount_kas: "5000000", treasury_address: TREASURY, valid_until: new Date(Date.now() + 600000).toISOString(),
};
function liveSettlement(refund) {
  const now = new Date().toISOString();
  return {
    id: SETTLEMENT_ID, pay_order_id: "11111111-2222-4333-8444-555555555555", session_id: SID, network: "kaspa:testnet-10", rail: "base:usdc", provider: "mock",
    status: "waiting", provider_status: "waiting", fee_bearer: "buyer", merchant_payout_usd: "49.990000", merchant_payout_address: EVM, buyer_refund_address: refund,
    swap_deposit_address: DEPOSIT, treasury_address: TREASURY, swap_input_sompi: Number(X), protocol_fee_sompi: Number(F), total_buyer_sompi: Number(X + F),
    outputs: [
      { role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) },
      { role: "protocol_fee", address: TREASURY, amount_sompi: Number(F) },
    ],
    oracle_kas_usd: "0.1", oracle_sources_used: 3, oracle_dispersion_bps: 4, spread_bps: 50, rate_id: "r1", quote_expires_at: new Date(Date.now() + 600000).toISOString(),
    buyer_kas_txid: null, swap_order_id: "mock-1", swap_tx_hash: null, merchant_stablecoin_tx_hash: null, receipt: null, error_code: null, error_message: null,
    created_at: now, updated_at: now, settled_at: null,
  };
}
const POLL = (p) => p.startsWith("/api/pay/sessions/");

async function quoteThenLock(attrs, demoSession, endpoint) {
  const loaded = loadCheckoutJs((path, reqBody, method) => {
    if (path === "/api/pay/config") return [200, DEMO_PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, demoSession)];
    if (POLL(path)) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, demoSession)];
    if (path === endpoint + "/config") return [200, STABLE_CONFIG];
    if (path === endpoint + "/quote") return [200, { ...STABLE_QUOTE }];
    // The gateway has no merchant pay order for public /pay demo sessions, so a live lock there is a 404.
    if (path === endpoint + "/settlements" && method === "POST") return demoSession ? [404, { error: { code: "order_not_found" } }] : [201, liveSettlement(reqBody.buyer_refund_address)];
    return [404, {}];
  }, attrs, "https://kasgate.test");
  loaded.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(loaded.body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(30);
  byAttr(root, "data-kasgate-stable-lock").click();
  await sleep(30);
  return { ...loaded, root };
}

test("/pay demo: live stablecoin quote still loads, locking it uses the local sandbox simulation (no POST /settlements) and settles", async () => {
  const demoEndpoint = "/api/pay/demo/stablecoin";
  const { api, root, calls, events } = await quoteThenLock(
    { "data-demo": "true", "data-stablecoin-endpoint": demoEndpoint, "data-usdc-base-address": EVM, "data-usdt-trc20-address": TRON },
    true,
    demoEndpoint,
  );
  const quote = calls.find((c) => c.path === demoEndpoint + "/quote");
  assert.ok(quote, "demo still requests a live quote: " + calls.map((c) => c.method + " " + c.path).join(", "));
  assert.deepEqual(quote.body, { settlement_rail: "base:usdc", merchant_payout_usd: "49.99" });
  assert.equal(calls.filter((c) => c.path.startsWith(demoEndpoint + "/settlements")).length, 0, "locking a demo quote must not POST /settlements");
  assert.equal(byAttr(root, "data-kasgate-swap-mode").textContent, "Sandbox simulation");
  const sim = byAttr(root, "data-kasgate-stable-simulate");
  assert.ok(!sim.hasAttribute("hidden"), "locked demo settlement offers the sandbox payment simulation");
  sim.click();
  for (let n = 0; n < 80; n++) {
    if (byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status") === "finished") break;
    await sleep(100);
  }
  assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), "finished");
  const done = events.find((e) => e.type === "kasgate-pay:stablecoin-settled");
  assert.ok(done, "demo settlement completes");
  assert.equal(done.detail.sandbox, true);
  assert.equal(done.detail.rail, "base:usdc");
  assert.equal(calls.filter((c) => c.path.includes("/settlements")).length, 0);
  api.close();
});

test("merchant checkout (non-demo): locking a stablecoin quote still POSTs to the live /settlements route", async () => {
  const endpoint = "/api/pay/stablecoin";
  const { api, root, calls } = await quoteThenLock({ "data-usdc-base-address": EVM }, false, endpoint);
  assert.ok(calls.some((c) => c.path === endpoint + "/quote"));
  const locks = calls.filter((c) => c.path === endpoint + "/settlements" && c.method === "POST");
  assert.equal(locks.length, 1, "merchant lock opens a live settlement");
  assert.equal(locks[0].body.session_id, SID);
  assert.equal(locks[0].body.settlement_rail, "base:usdc");
  assert.notEqual(byAttr(root, "data-kasgate-swap-mode").textContent, "Sandbox simulation");
  assert.ok(byAttr(root, "data-kasgate-stable-simulate").hasAttribute("hidden"));
  api.close();
});
