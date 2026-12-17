import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import {
  isCustomerRefundAddress,
  isKaspaAddressForNetwork,
  isKaspaTestnetAddress,
  validateSettlementAddress,
} from "./kasgate-pay.ts";
import { validateBuyerRefundAddress } from "./kasgate-pay-stablecoin.ts";
import { KASGATE_PAY_AUTO_JS, kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";

// Mainnet KasGate Pay: v0 (Schnorr) and v1 (ECDSA) kaspa: addresses; the TN10 build stays kaspatest:-only.
const MAIN_SCHNORR = "kaspa:qpx5kmx3xcgr9j5m62htnkgq4fx5tk02mq9vjs3nwnz9rfe9f5rkvz0673pmd";
const MAIN_ECDSA = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr";
const TEST_SCHNORR = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";
const MAINNET = "kaspa:mainnet";
const TN10 = "kaspa:testnet-10";

function loadAutoJs(source) {
  const window = {};
  const document = { readyState: "loading", currentScript: null, title: "Test", addEventListener() {}, querySelectorAll() { return []; } };
  const context = vm.createContext({ window, document, URL, console, setTimeout, clearTimeout, BigInt, Uint8Array, unescape, encodeURIComponent });
  vm.runInContext(source, context);
  return window.KasGatePay;
}

test("Kaspa address validation is network-matched (v0 Schnorr and v1 ECDSA on mainnet)", () => {
  for (const address of [MAIN_SCHNORR, MAIN_ECDSA]) {
    assert.equal(isKaspaAddressForNetwork(address, MAINNET), true, address);
    assert.equal(isKaspaAddressForNetwork(address, TN10), false, address);
  }
  assert.equal(isKaspaAddressForNetwork(TEST_SCHNORR, TN10), true);
  assert.equal(isKaspaAddressForNetwork(TEST_SCHNORR, MAINNET), false);
  assert.equal(isKaspaAddressForNetwork(MAIN_ECDSA.slice(0, -1) + "q", MAINNET), false, "checksum");
  assert.equal(isKaspaAddressForNetwork(MAIN_ECDSA.toUpperCase(), MAINNET), false);
  assert.equal(isKaspaTestnetAddress(MAIN_SCHNORR), false);
  // v1 (ECDSA, 33-byte key) and v8 (P2SH) testnet addresses: the version byte is decoded from the first 8 payload bits.
  assert.equal(isKaspaTestnetAddress("kaspatest:qypqzqsrqszsvpcgpy9qkrqdpc83qygjzv2p29shrqv35xcur50p7gq8cweg7cq"), true, "v1 ecdsa");
  assert.equal(isKaspaTestnetAddress("kaspatest:pr89wgtzs5f9qphvrqvhhkqcggsua7j4nwc8npqsmxd9hwjmqlx36gz5l6t4g"), true, "v8 p2sh");
});

test("settlement and customer refund addresses follow the network", () => {
  assert.deepEqual(validateSettlementAddress("kas:kaspa", MAIN_ECDSA, MAINNET), { ok: true, value: MAIN_ECDSA });
  assert.deepEqual(validateSettlementAddress("kas:kaspa", MAIN_SCHNORR, MAINNET), { ok: true, value: MAIN_SCHNORR });
  const testOnMain = validateSettlementAddress("kas:kaspa", TEST_SCHNORR, MAINNET);
  assert.equal(testOnMain.ok, false);
  assert.match(testOnMain.ok ? "" : testOnMain.error, /mainnet/);
  // Default build (testnet-10) is unchanged.
  assert.equal(validateSettlementAddress("kas:kaspa", MAIN_SCHNORR).ok, false);
  assert.equal(validateSettlementAddress("kas:kaspa", TEST_SCHNORR).ok, true);
  assert.equal(isCustomerRefundAddress(MAIN_ECDSA, MAINNET), true);
  assert.equal(isCustomerRefundAddress(TEST_SCHNORR, MAINNET), false);
  assert.equal(isCustomerRefundAddress(MAIN_ECDSA), false);
});

test("stablecoin buyer refund address follows the network", () => {
  assert.deepEqual(validateBuyerRefundAddress(MAIN_ECDSA, { network: MAINNET }), { ok: true, value: MAIN_ECDSA });
  const wrong = validateBuyerRefundAddress(TEST_SCHNORR, { network: MAINNET });
  assert.equal(wrong.ok, false);
  assert.match(wrong.ok ? "" : wrong.error, /Testnet addresses are not accepted/);
  assert.equal(validateBuyerRefundAddress(MAIN_SCHNORR).ok, false); // default testnet-10 build
});

test("mainnet auto.js accepts kaspa: addresses, refuses kaspatest:, and never offers the sandbox", () => {
  const source = kasgatePayAutoJs(MAINNET);
  assert.ok(source.includes('var NETWORK = "kaspa:mainnet";'));
  assert.doesNotThrow(() => new Function(source));
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(/.test(source));
  const api = loadAutoJs(source);
  assert.equal(api.validateAddress("kas:kaspa", MAIN_SCHNORR), true);
  assert.equal(api.validateAddress("kas:kaspa", MAIN_ECDSA), true);
  assert.equal(api.validateAddress("kas:kaspa", TEST_SCHNORR), false);
  assert.equal(api.checkRefundAddress(MAIN_ECDSA).ok, true);
  const refused = api.checkRefundAddress(TEST_SCHNORR);
  assert.equal(refused.ok, false);
  assert.match(refused.error, /Testnet addresses are not accepted/);
  assert.ok(source.includes("var wantDemo = !IS_MAINNET && "));
});

test("testnet-10 auto.js build is unchanged", () => {
  assert.equal(KASGATE_PAY_AUTO_JS, kasgatePayAutoJs(TN10));
  assert.equal(kasgatePayAutoJs(), KASGATE_PAY_AUTO_JS);
  const api = loadAutoJs(KASGATE_PAY_AUTO_JS);
  assert.equal(api.validateAddress("kas:kaspa", TEST_SCHNORR), true);
  assert.equal(api.validateAddress("kas:kaspa", MAIN_SCHNORR), false);
  assert.equal(api.checkRefundAddress(MAIN_SCHNORR).ok, false);
});
