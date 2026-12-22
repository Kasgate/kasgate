import assert from "node:assert/strict";
import test from "node:test";
import {
  buildCanonicalKaspaUri,
  buildWalletDeepLink,
  detectInjectedWallets,
  kasDecimalToSompi,
  MAX_KASPA_URI_MEMO_CHARS,
  normalizeKaspaAddress,
  parseSompiAmount,
  sompiToKasDecimal,
  WALLET_TARGETS,
} from "./kaspa-uri.ts";

const MAINNET_ADDR = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr";
const TESTNET_ADDR = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";

test("normalizeKaspaAddress enforces exact HRP and rejects double-prefixing", () => {
  assert.equal(normalizeKaspaAddress("  " + MAINNET_ADDR.toUpperCase() + "  ", "kaspa:mainnet"), MAINNET_ADDR);
  assert.equal(normalizeKaspaAddress(TESTNET_ADDR, "kaspa:testnet-10"), TESTNET_ADDR);

  // Reject network HRP mismatch
  assert.throws(() => normalizeKaspaAddress(TESTNET_ADDR, "kaspa:mainnet"), /must start with kaspa:/);
  assert.throws(() => normalizeKaspaAddress(MAINNET_ADDR, "kaspa:testnet-10"), /must start with kaspatest:/);

  // Reject double-prefixing
  assert.throws(() => normalizeKaspaAddress("kaspa:" + MAINNET_ADDR, "kaspa:mainnet"), /double-prefixed/);
  assert.throws(() => normalizeKaspaAddress("kaspatest:" + TESTNET_ADDR, "kaspa:testnet-10"), /double-prefixed/);

  // Reject malformed / empty
  assert.throws(() => normalizeKaspaAddress("", "kaspa:mainnet"), /required/);
  assert.throws(() => normalizeKaspaAddress("kaspa:short", "kaspa:mainnet"), /Invalid Kaspa address/);
});

test("sompiToKasDecimal uses BigInt arithmetic with zero float drift", () => {
  assert.equal(sompiToKasDecimal(1n), "0.00000001");
  assert.equal(sompiToKasDecimal(10n), "0.0000001");
  assert.equal(sompiToKasDecimal(100_000_000n), "1");
  assert.equal(sompiToKasDecimal(125_000_000n), "1.25");
  assert.equal(sompiToKasDecimal(123_456_789n), "1.23456789");
  assert.equal(sompiToKasDecimal("999999999999999999"), "9999999999.99999999");
  assert.equal(sompiToKasDecimal(30_000_000), "0.3");

  // Reject invalid amounts
  assert.throws(() => parseSompiAmount(0n), /greater than zero/);
  assert.throws(() => parseSompiAmount(-5n), /greater than zero/);
  assert.throws(() => parseSompiAmount(1.5), /safe integer/);
  assert.throws(() => parseSompiAmount(Number.MAX_SAFE_INTEGER + 1), /safe integer/);
  assert.throws(() => parseSompiAmount("12.34"), /1 to 18 decimal digits/);
  assert.throws(() => parseSompiAmount(1_000_000_000_000_000_000n), /exceeds maximum/);
});

test("kasDecimalToSompi converts exact KAS strings without float drift", () => {
  assert.equal(kasDecimalToSompi("0.00000001"), 1n);
  assert.equal(kasDecimalToSompi("0.1"), 10_000_000n);
  assert.equal(kasDecimalToSompi("0.3"), 30_000_000n);
  assert.equal(kasDecimalToSompi("12.3456789"), 1_234_567_890n);
  assert.equal(kasDecimalToSompi("100"), 10_000_000_000n);
  assert.throws(() => kasDecimalToSompi("0"), /out of range/);
  assert.throws(() => kasDecimalToSompi("-1"), /Invalid KAS decimal/);
  assert.throws(() => kasDecimalToSompi("1.123456789"), /Invalid KAS decimal/);
});

test("buildCanonicalKaspaUri builds canonical mainnet & testnet URIs with memo bounds", () => {
  const mainnetUri = buildCanonicalKaspaUri({
    address: MAINNET_ADDR,
    amountSompi: 125_000_000n,
    label: "Acme Coffee",
    memo: "order#42 & tip",
    network: "kaspa:mainnet",
  });
  assert.equal(
    mainnetUri,
    MAINNET_ADDR + "?amount=1.25&label=Acme%20Coffee&message=order%2342%20%26%20tip",
  );
  assert.ok(!mainnetUri.startsWith("kaspa:kaspa:"));

  const testnetUri = buildCanonicalKaspaUri({
    address: TESTNET_ADDR,
    amountKas: "0.3",
    memo: "x".repeat(MAX_KASPA_URI_MEMO_CHARS + 50),
    network: "kaspa:testnet-10",
  });
  assert.ok(testnetUri.startsWith(TESTNET_ADDR + "?amount=0.3&message="));
  const msg = decodeURIComponent(testnetUri.split("message=")[1]);
  assert.equal(msg.length, MAX_KASPA_URI_MEMO_CHARS);
});

test("WALLET_TARGETS includes all 6 required wallets and deep-link validator fails closed", () => {
  const names = WALLET_TARGETS.map((w) => w.name);
  assert.deepEqual(names, ["KasWare", "Kastle", "KaspaCom", "Kaspium", "Tangem", "Ledger"]);

  const valid = buildCanonicalKaspaUri({ address: MAINNET_ADDR, amountSompi: 100_000_000n, network: "kaspa:mainnet" });
  assert.equal(buildWalletDeepLink("kaspium", valid, "kaspa:mainnet"), valid);
  assert.throws(() => buildWalletDeepLink("kaspium", "javascript:alert(1)", "kaspa:mainnet"), /Invalid Kaspa payment URI/);
  assert.throws(() => buildWalletDeepLink("kaspium", "kaspa:" + valid, "kaspa:mainnet"), /Invalid Kaspa payment URI/);
  assert.throws(() => buildWalletDeepLink("kaspium", valid, "kaspa:testnet-10"), /Invalid Kaspa payment URI/);

  assert.deepEqual(detectInjectedWallets({}), { kasware: false, kastle: false });
  assert.deepEqual(detectInjectedWallets({ kasware: { sendKaspa() {} }, kastle: { sendKaspa() {} } }), {
    kasware: true,
    kastle: true,
  });
});

test("normalizeKaspaAddress rejects a corrupted bech32 checksum", () => {
  const badMain = MAINNET_ADDR.slice(0, -1) + (MAINNET_ADDR.endsWith("q") ? "p" : "q");
  const badTest = TESTNET_ADDR.slice(0, -1) + (TESTNET_ADDR.endsWith("q") ? "p" : "q");
  assert.notEqual(badMain, MAINNET_ADDR);
  assert.throws(() => normalizeKaspaAddress(badMain, "kaspa:mainnet"), /checksum/);
  assert.throws(() => normalizeKaspaAddress(badTest, "kaspa:testnet-10"), /checksum/);
  assert.throws(
    () => buildCanonicalKaspaUri({ address: badTest, amountSompi: 100_000_000n, network: "kaspa:testnet-10" }),
    /checksum/,
  );
});
