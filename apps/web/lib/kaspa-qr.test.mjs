import * as exchangeFs from "node:fs";
import * as exchangeVm from "node:vm";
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

import { spawnSync as exchangeSpawn } from "node:child_process";
import { EXCHANGE_PAY_COPY } from "./exchange-pay-copy.ts";
import { kasgatePayAutoJs as exchangeAutoJs } from "./kasgate-pay-auto-js.ts";

test("all four checkout surfaces render the shared exchange payment steps on both networks", () => {
  const { readFileSync: readText } = exchangeFs;
  const read = (p) => readText(new URL("../" + p, import.meta.url), "utf8");
  assert.deepEqual(EXCHANGE_PAY_COPY, {
    label: "Pay from your exchange",
    steps: ["Buy KAS.", "Send it to this payment address.", "Come back to this open tab."],
  });
  for (const text of [EXCHANGE_PAY_COPY.label, ...EXCHANGE_PAY_COPY.steps]) {
    assert.doesNotMatch(text, /[-\u2013\u2014]|\b(?:beta|v2)\b/i);
  }

  const surfaces = [
    ["hosted checkout", "components/pay-v2-checkout.tsx", /<KaspaQrCard\s+mode="single"\s+address=\{depositAddress\}/],
    ["preview modal", "components/checkout-preview-modal.tsx", /<KaspaQrCard\s+mode="single"\s+address=\{sampleAddress\}/],
  ];
  const card = read("components/kaspa-qr-card.tsx");
  assert.match(card, /<ExchangePaySteps>[\s\S]*?<CopyButton value=\{singleData\.plainAddress\}[\s\S]*?<CopyButton value=\{singleData\.kas\}[\s\S]*?<\/ExchangePaySteps>/);
  const pos = read("components/pos-counter.tsx");
  const posScreen = pos.slice(pos.indexOf('data-testid="pos-qr-screen"'));
  assert.match(posScreen, /<ExchangePaySteps[^>]*>[\s\S]*?label="Copy address"[\s\S]*?label="Copy KAS amount"[\s\S]*?<\/ExchangePaySteps>/);
  assert.match(read("components/exchange-pay-steps.tsx"), /EXCHANGE_PAY_COPY/);

  for (const network of ["kaspa:testnet-10", "kaspa:mainnet"]) {
    const address = network === "kaspa:mainnet" ? MAINNET_ADDR : TESTNET_ADDR;
    const code = [
      'const { createRequire } = await import("node:module");',
      'const req = createRequire(process.cwd() + "/package.json");',
      'const React = req("react"); globalThis.React = React;',
      'const server = req("react-dom/server");',
      'const card = await import("./components/kaspa-qr-card.tsx");',
      'const pos = await import("./components/exchange-pay-steps.tsx");',
      'const Card = card.KaspaQrCard ?? card.default.KaspaQrCard;',
      'const Steps = pos.ExchangePaySteps ?? pos.default.ExchangePaySteps;',
      'const render = (c, p) => server.renderToStaticMarkup(React.createElement(c, p));',
      'const address = ' + JSON.stringify(address) + ';',
      'const network = ' + JSON.stringify(network) + ';',
      'console.log(JSON.stringify([',
      '  render(Card, { mode: "single", address, amountSompi: "150000000", network }),',
      '  render(Card, { mode: "single", address, amountSompi: "150000000", network, title: "Preview QR code", testId: "checkout-preview-qr-card" }),',
      '  render(Steps, { className: "mt-3", children: null }),',
      ']));',
    ].join("\n");
    const env = { ...process.env, NEXT_PUBLIC_KASPA_NETWORK: network };
    delete env.NODE_OPTIONS;
    const out = exchangeSpawn(new URL("../node_modules/.bin/tsx", import.meta.url).pathname, ["--input-type=module", "-e", code], { encoding: "utf8", env });
    assert.equal(out.status, 0, out.stderr);
    const pages = JSON.parse(out.stdout);
    assert.equal(pages.length, 3);
    pages.forEach((html, i) => {
      const name = i < 2 ? surfaces[i][0] : "POS customer screen";
      if (i < 2) assert.match(read(surfaces[i][1]), surfaces[i][2], name);
      const block = html.slice(html.indexOf('data-testid="exchange-pay-steps"'));
      assert.ok(html.includes('data-testid="exchange-pay-steps"'), name);
      assert.ok(block.includes(EXCHANGE_PAY_COPY.label), name);
      const list = block.match(/<ol[^>]*>([\s\S]*?)<\/ol>/);
      assert.ok(list, name);
      assert.deepEqual([...list[1].matchAll(/<li[^>]*>(.*?)<\/li>/g)].map((m) => m[1]), [...EXCHANGE_PAY_COPY.steps], name);
      if (i < 2) {
        assert.ok(block.indexOf(EXCHANGE_PAY_COPY.label) < block.indexOf("Copy address"), name);
        assert.ok(block.includes("Copy KAS amount"), name);
      }
    });

    const js = exchangeAutoJs(network);
    const begin = js.indexOf("var exchangePayIcon =");
    const end = js.indexOf("function setDirectQrMode", begin);
    assert.ok(begin >= 0 && end > begin);
    const segment = js.slice(begin, end);
    assert.doesNotMatch(segment, /innerHTML|outerHTML|insertAdjacentHTML|document\.write/);
    const nodes = [];
    const make = (tag) => ({
      tag, children: [], textContent: "",
      setAttribute() {},
      appendChild(child) { this.children.push(child); return child; },
    });
    const context = {
      document: { createElement: make, createElementNS: (_ns, tag) => make(tag) },
      EXCHANGE_PAY_COPY: JSON.parse(js.match(/var EXCHANGE_PAY_COPY = (.*);/)[1]),
      directPayRows: make("div"),
      h(tag, props, children = []) {
        const el = make(tag);
        el.textContent = props?.text ?? "";
        for (const child of children) el.appendChild(child);
        return el;
      },
    };
    const rendered = exchangeVm.runInNewContext(segment + "\nexchangePay;", context);
    const walk = (n) => {
      if (typeof n === "string") { nodes.push({ tag: "#text", textContent: n }); return; }
      nodes.push(n);
      for (const c of n.children) walk(c);
    };
    walk(rendered);
    assert.ok(nodes.some((n) => n.textContent === EXCHANGE_PAY_COPY.label));
    assert.deepEqual(nodes.filter((n) => n.tag === "li").map((n) => n.textContent), [...EXCHANGE_PAY_COPY.steps]);
    assert.equal(nodes.filter((n) => n.tag === "ol").length, 1);
    assert.ok(rendered.children.includes(context.directPayRows));
    assert.match(js, /var walletCard = h\("div"[\s\S]*?exchangePay,[\s\S]*?walletMsg,/);
    assert.equal(js.includes("innerHTML"), false);
  }
});
