import assert from "node:assert/strict";
import test from "node:test";
import {
  AtomicTwoOutputQrRefusalError,
  buildKaspaQrUri,
  buildPlainKaspaQrAddress,
  formatAtomicTwoOutputDetails,
  formatSompiAsKas,
  MAX_QR_MESSAGE_BYTES,
  MIN_QR_QUIET_ZONE,
  renderKaspaQrSvgData,
  validateKaspaQrAddress,
  optionalQrMessage,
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

test("outputCount fails closed unless it is exactly the integer 1", () => {
  const base = { address: TESTNET_ADDR, amountSompi: 100_000_000n, network: "kaspa:testnet-10" };
  assert.equal(buildKaspaQrUri({ ...base, outputCount: 1 }), `${TESTNET_ADDR}?amount=1`);
  assert.equal(buildKaspaQrUri(base), `${TESTNET_ADDR}?amount=1`);
  for (const bad of [0, 2, 3, -1, 1.5, NaN, Infinity, "1", "2", null, true]) {
    assert.throws(
      () => buildKaspaQrUri({ ...base, outputCount: bad }),
      AtomicTwoOutputQrRefusalError,
      "outputCount " + String(bad) + " must be refused",
    );
  }
});

test("optionalQrMessage keeps only printable ASCII messages of at most 64 bytes", () => {
  assert.equal(optionalQrMessage("order-42"), "order-42");
  assert.equal(optionalQrMessage("a".repeat(64)), "a".repeat(64));
  assert.equal(optionalQrMessage("a".repeat(65)), undefined);
  assert.equal(optionalQrMessage("caf\u00e9"), undefined);
  assert.equal(optionalQrMessage("line\nbreak"), undefined);
  assert.equal(optionalQrMessage(""), undefined);
  assert.equal(optionalQrMessage(null), undefined);
  const uri = buildKaspaQrUri({
    address: TESTNET_ADDR,
    amountSompi: 100_000_000n,
    network: "kaspa:testnet-10",
    message: optionalQrMessage("x".repeat(65)),
  });
  assert.equal(uri, `${TESTNET_ADDR}?amount=1`);
});

test("checkout QR URIs are built through kaspa-qr, not the legacy URI builder", async () => {
  const { readFileSync } = await import("node:fs");
  const checkout = readFileSync(new URL("../components/pay-v2-checkout.tsx", import.meta.url), "utf8");
  const card = readFileSync(new URL("../components/kaspa-qr-card.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(checkout, /buildCanonicalKaspaUri/);
  assert.match(checkout, /buildKaspaQrUri\(\{/);
  assert.match(checkout, /optionalQrMessage\(/);
  assert.doesNotMatch(card, /props\.uri \?\?/);
});


test("buildPlainKaspaQrAddress returns plain address for single output and refuses atomic two output", () => {
  const plain = buildPlainKaspaQrAddress({
    address: "  " + TESTNET_ADDR.toUpperCase() + "  ",
    network: "kaspa:testnet-10",
    outputCount: 1,
  });
  assert.equal(plain, TESTNET_ADDR);
  assert.ok(!plain.includes("?amount="), "plain address payload must not contain ?amount=");

  assert.throws(
    () =>
      buildPlainKaspaQrAddress({
        address: TESTNET_ADDR,
        network: "kaspa:testnet-10",
        isAtomicTwoOutput: true,
      }),
    AtomicTwoOutputQrRefusalError,
  );
  assert.throws(
    () =>
      buildPlainKaspaQrAddress({
        address: TESTNET_ADDR,
        network: "kaspa:testnet-10",
        outputCount: 2,
      }),
    AtomicTwoOutputQrRefusalError,
  );
});

test("KaspaQrCard exposes primary mobile Open in Kaspa wallet CTA and plain address QR fallback", async () => {
  const { readFileSync } = await import("node:fs");
  const card = readFileSync(new URL("../components/kaspa-qr-card.tsx", import.meta.url), "utf8");
  assert.match(card, /data-testid="open-kaspa-uri"/);
  assert.match(card, /Open in Kaspa wallet/);
  assert.match(card, /w-full justify-center/);
  assert.match(card, /data-testid="qr-mode-plain-address"/);
  assert.match(card, /data-testid="kaspa-plain-address-qr-svg"/);
  assert.ok(
    card.includes("Wallet rejects amount links? Scan the plain address QR or copy address and exact KAS below."),
    "plain address QR fallback note present and dash free",
  );
});
