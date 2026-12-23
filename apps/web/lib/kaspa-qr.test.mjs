import assert from "node:assert/strict";
import test from "node:test";
import {
  AtomicTwoOutputQrRefusalError,
  buildKaspaQrUri,
  formatAtomicTwoOutputDetails,
  formatSompiAsKas,
  MAX_QR_MESSAGE_BYTES,
  MIN_QR_QUIET_ZONE,
  renderKaspaQrSvgData,
  validateKaspaQrAddress,
  validateQrMessage,
} from "./kaspa-qr.ts";

const MAINNET_ADDR = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr";
const TESTNET_ADDR = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";

test("formatSompiAsKas uses pure BigInt arithmetic with zero float drift and trims trailing zeros", () => {
  assert.equal(formatSompiAsKas(1n), "0.00000001");
  assert.equal(formatSompiAsKas(10n), "0.0000001");
  assert.equal(formatSompiAsKas(100_000_000n), "1");
  assert.equal(formatSompiAsKas(150_000_000n), "1.5");
  assert.equal(formatSompiAsKas(123_456_789n), "1.23456789");
  assert.equal(formatSompiAsKas("999999999999999999"), "9999999999.99999999");
  assert.equal(formatSompiAsKas(30_000_000), "0.3");

  assert.throws(() => formatSompiAsKas(0n), /greater than zero/);
  assert.throws(() => formatSompiAsKas(-1n), /greater than zero/);
  assert.throws(() => formatSompiAsKas(1.5), /safe integer/);
  assert.throws(() => formatSompiAsKas("12.34"), /decimal digits/);
});

test("validateKaspaQrAddress rejects double-prefixing and network HRP mismatches", () => {
  assert.equal(validateKaspaQrAddress("  " + MAINNET_ADDR.toUpperCase() + "  ", "kaspa:mainnet"), MAINNET_ADDR);
  assert.equal(validateKaspaQrAddress(TESTNET_ADDR, "kaspa:testnet-10"), TESTNET_ADDR);

  assert.throws(() => validateKaspaQrAddress("kaspa:" + MAINNET_ADDR, "kaspa:mainnet"), /double prefixed/i);
  assert.throws(() => validateKaspaQrAddress("kaspatest:" + TESTNET_ADDR, "kaspa:testnet-10"), /double prefixed/i);
  assert.throws(() => validateKaspaQrAddress("kaspa:" + TESTNET_ADDR, "kaspa:testnet-10"), /double prefixed/i);

  assert.throws(() => validateKaspaQrAddress(TESTNET_ADDR, "kaspa:mainnet"), /must start with kaspa:/);
  assert.throws(() => validateKaspaQrAddress(MAINNET_ADDR, "kaspa:testnet-10"), /must start with kaspatest:/);
  assert.throws(() => validateKaspaQrAddress("kaspa:notavalidaddress", "kaspa:mainnet"), /Invalid Kaspa address/);
});

test("buildKaspaQrUri builds canonical URIs and validates optional ASCII <= 64 byte message", () => {
  const uri = buildKaspaQrUri({
    address: MAINNET_ADDR,
    amountSompi: 150_000_000n,
    network: "kaspa:mainnet",
  });
  assert.equal(uri, `${MAINNET_ADDR}?amount=1.5`);
  assert.ok(!uri.startsWith("kaspa:kaspa:"));

  const withMsg = buildKaspaQrUri({
    address: TESTNET_ADDR,
    amountSompi: 1n,
    network: "kaspa:testnet-10",
    message: "Order #42",
  });
  assert.equal(withMsg, `${TESTNET_ADDR}?amount=0.00000001&message=Order%20%2342`);

  assert.equal(validateQrMessage("a".repeat(MAX_QR_MESSAGE_BYTES)), "a".repeat(MAX_QR_MESSAGE_BYTES));
  assert.throws(() => validateQrMessage("a".repeat(MAX_QR_MESSAGE_BYTES + 1)), /at most 64 bytes/);
  assert.throws(() => validateQrMessage("Order 🚀"), /printable ASCII/);
  assert.throws(() => validateQrMessage("line1\nline2"), /printable ASCII/);
});

test("fail-closed atomic two-output rule refuses single-output QR URI", () => {
  assert.throws(
    () =>
      buildKaspaQrUri({
        address: TESTNET_ADDR,
        amountSompi: 500_000_000n,
        network: "kaspa:testnet-10",
        isAtomicTwoOutput: true,
      }),
    (err) => err instanceof AtomicTwoOutputQrRefusalError && err.code === "atomic_two_output_single_qr_refused",
  );

  assert.throws(
    () =>
      buildKaspaQrUri({
        address: MAINNET_ADDR,
        amountSompi: 500_000_000n,
        network: "kaspa:mainnet",
        outputCount: 2,
      }),
    AtomicTwoOutputQrRefusalError,
  );
});

test("formatAtomicTwoOutputDetails returns both outputs, combined total, and allowSingleOutputQr=false", () => {
  const details = formatAtomicTwoOutputDetails({
    swapInputSompi: 502_412_060_31n,
    swapDepositAddress: TESTNET_ADDR,
    protocolFeeSompi: 376_809_045n,
    treasuryAddress: TESTNET_ADDR,
    network: "kaspa:testnet-10",
    settlementAsset: "USDC",
  });

  assert.equal(details.allowSingleOutputQr, false);
  assert.match(details.notice, /ONE Kaspa transaction/);
  assert.equal(details.output1.kas, "502.41206031");
  assert.equal(details.output2.kas, "3.76809045");
  assert.equal(details.totalSompi, 50_618_015_076n);
  assert.equal(details.totalKas, "506.18015076");
});

test("renderKaspaQrSvgData generates local inline black-on-white SVG with quiet zone >= 4 and zero external URLs", () => {
  const uri = buildKaspaQrUri({
    address: TESTNET_ADDR,
    amountSompi: 250_000_000n,
    network: "kaspa:testnet-10",
  });
  const svg = renderKaspaQrSvgData(uri, { quietZone: 2, size: 208 });
  assert.equal(svg.quietZone, MIN_QR_QUIET_ZONE);
  assert.equal(svg.foreground, "#000000");
  assert.equal(svg.background, "#FFFFFF");
  assert.equal(svg.errorCorrectionLevel, "M");
  assert.ok(svg.svgMarkup.startsWith("<svg "));
  assert.ok(svg.svgMarkup.endsWith("</svg>"));
  assert.ok(svg.path.length > 20);
  // Strip only the standard SVG XML namespace and verify zero external http/https URLs exist.
  const withoutXmlns = svg.svgMarkup.replace('xmlns="http://www.w3.org/2000/svg"', "");
  assert.doesNotMatch(withoutXmlns, /https?:\/\//i);
});
