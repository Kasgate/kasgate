import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { SELLER_PREPAID_NOTE, buildCallFeePreview, sellerProceedsPreview } from "./fee-preview.ts";
import { PREPAID_CREDIT_FEE_LINE } from "./prepaid-fee-copy.ts";
import { getDocMarkdownForSlug } from "./docs-markdown.ts";
import { parseKasToSompi, sompiToKasPlain } from "./sompi.ts";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(resolve(root, p), "utf8");

test("seller preview shows exact proceeds for direct calls", () => {
  for (const [price, kept, fee] of [
    ["0.6", "0.4", "0.2"],
    ["1", "0.8", "0.2"],
    ["2", "1.8", "0.2"],
    ["20", "19.8", "0.2"],
    ["20.00000001", "19.8", "0.20000001"],
    ["100.12345678", "99.12222221", "1.00123457"],
    ["9000000000.00000001", null, null],
  ]) {
    const sompi = parseKasToSompi(price);
    assert.ok(sompi !== null);
    const pct = (sompi * 100n + 9999n) / 10000n;
    const expectedFee = pct > 20_000_000n ? pct : 20_000_000n;
    const result = sellerProceedsPreview(price, 20_000_000n);
    assert.deepEqual(result, {
      kept: kept ?? sompiToKasPlain(sompi - expectedFee),
      fee: fee ?? sompiToKasPlain(expectedFee),
    });
    assert.equal(result.fee, sompiToKasPlain(expectedFee));
    const existing = buildCallFeePreview({ priceSompi: sompi, minOutputSompi: 20_000_000n });
    assert.equal(existing.find((line) => line.key === "kasgate_fee")?.value, result.fee + " KAS");
    assert.deepEqual(sellerProceedsPreview(price), result);
  }
  assert.deepEqual(sellerProceedsPreview("1", 30_000_000n), { kept: "0.7", fee: "0.3" });
});

test("seller preview handles empty and invalid prices", () => {
  for (const price of ["", "   ", ".", "abc", "-1", "0", "1e3", "1.2.3", "0.000000001", "0.1", "NaN", "Infinity"]) {
    assert.equal(sellerProceedsPreview(price), null, price);
  }
});

test("wizard renders the seller proceeds and prepaid note on both networks", () => {
  const wizard = read("components/seller-listing-wizard.tsx");
  const stepTwo = wizard.slice(wizard.indexOf("step === 2 ?"), wizard.indexOf("step === 3 && created"));
  assert.match(stepTwo, /<SellerProceedsPreview\s+currency=\{currency\}\s+price=\{priceKas\}\s+priceUsd=\{priceUsd\}\s+minOutputSompi=\{pricing\.status === "ready" \? pricing\.minOutput : undefined\}\s*\/>/);
  assert.equal(SELLER_PREPAID_NOTE, "Buyers who pay from prepaid credit pay 1% on deposits of 20 KAS or more, and you keep the full listed price on every call. Deposits below 20 KAS carry a 0.2 KAS fee on standard endpoints. Kaspa node endpoints are charged 1.5% on prepaid deposits, with a minimum fee of 0.2 KAS.");
  for (const network of ["kaspa:testnet-10", "kaspa:mainnet"]) {
    const code = [
      'import { createElement } from "react";',
      'import { createRequire } from "node:module";',
      'const req = createRequire(process.cwd() + "/package.json");',
      'const server = req("react-dom/server");',
      'globalThis.React = req("react");',
      'const mod = await import("./components/seller-proceeds-preview.tsx");',
      'const Preview = mod.SellerProceedsPreview ?? mod.default?.SellerProceedsPreview;',
      'const cases = [["KAS", "0.6"], ["KAS", "1"], ["KAS", "2"], ["KAS", ""], ["KAS", "abc"], ["KAS", "0.1"], ["USD", "1"]];',
      'console.log(JSON.stringify(cases.map(([currency, price]) => server.renderToStaticMarkup(createElement(Preview, { currency, price })))));',
    ].join("\n");
    const env = { ...process.env, NEXT_PUBLIC_KASPA_NETWORK: network };
    delete env.NODE_OPTIONS;
    const out = spawnSync(resolve(root, "node_modules/.bin/tsx"), ["--input-type=module", "-e", code], { cwd: root, env, encoding: "utf8" });
    assert.equal(out.status, 0, out.stderr);
    const pages = JSON.parse(out.stdout);
    assert.ok(pages[0].includes("On a direct call, you keep 0.4 KAS after a platform fee of 0.2 KAS."));
    assert.ok(pages[1].includes("On a direct call, you keep 0.8 KAS after a platform fee of 0.2 KAS."));
    assert.ok(pages[2].includes("On a direct call, you keep 1.8 KAS after a platform fee of 0.2 KAS."));
    for (const page of pages.slice(3)) assert.doesNotMatch(page, /On a direct call, you keep/);
    for (const page of pages) assert.ok(page.includes(SELLER_PREPAID_NOTE));
  }
});

test("directory, GateKeeper docs and fee disclosure share the prepaid credit line", () => {
  assert.equal(PREPAID_CREDIT_FEE_LINE, "Buyers who pay from prepaid credit pay 1% on deposits of 20 KAS or more, and the seller keeps the full listed price on every call. Deposits below 20 KAS carry a 0.2 KAS fee on standard endpoints. Kaspa node endpoints are charged 1.5% on prepaid deposits, with a minimum fee of 0.2 KAS.");
  const directory = read("app/directory/page.tsx");
  const feeLine = directory.indexOf("platform fee {result.data.platform_fee_bps / 100}%");
  assert.ok(feeLine >= 0);
  assert.ok(directory.slice(feeLine, directory.indexOf("<DirectoryExplorer")).includes("{PREPAID_CREDIT_FEE_LINE}"));

  const docs = read("app/docs/gatekeeper/page.tsx");
  const docsFees = docs.slice(docs.indexOf('<section id="fees"'));
  assert.ok(docsFees.slice(0, docsFees.indexOf("</section>")).includes("{PREPAID_CREDIT_FEE_LINE}"));

  const fees = read("app/legal/fees/page.tsx");
  const gatekeeper = fees.slice(fees.indexOf('id: "gatekeeper"'), fees.indexOf('id: "swap"'));
  assert.ok(gatekeeper.includes("{PREPAID_CREDIT_FEE_LINE}"));

  for (const isTestnet of [true, false]) {
    const markdown = getDocMarkdownForSlug("gatekeeper", isTestnet);
    assert.ok(markdown?.includes(PREPAID_CREDIT_FEE_LINE));
  }
  for (const text of [PREPAID_CREDIT_FEE_LINE, SELLER_PREPAID_NOTE]) {
    assert.doesNotMatch(text, /[-\u2013\u2014]|vault|beta|v2/i);
  }
});

test("exact scheme preview keeps the full price with no platform fee", () => {
  assert.deepEqual(sellerProceedsPreview("0.6", 20_000_000n, "exact"), { kept: "0.6", fee: "0" });
  assert.deepEqual(sellerProceedsPreview("0.2", undefined, "exact"), { kept: "0.2", fee: "0" });
  assert.deepEqual(sellerProceedsPreview("100.12345678", 30_000_000n, "exact"), { kept: "100.12345678", fee: "0" });
  for (const price of ["", "abc", "-1", "0", "0.1", "0.19999999"]) {
    assert.equal(sellerProceedsPreview(price, undefined, "exact"), null, price);
  }
  assert.deepEqual(sellerProceedsPreview("0.6"), { kept: "0.4", fee: "0.2" });
});

test("seller preview renders exact scheme proceeds alongside other direct payments", () => {
  const code = [
    'import { createElement } from "react";',
    'import { createRequire } from "node:module";',
    'const req = createRequire(process.cwd() + "/package.json");',
    'const server = req("react-dom/server");',
    'globalThis.React = req("react");',
    'const mod = await import("./components/seller-proceeds-preview.tsx");',
    'const Preview = mod.SellerProceedsPreview ?? mod.default?.SellerProceedsPreview;',
    "const cases = [",
    '  { currency: "KAS", price: "0.6" },',
    '  { currency: "USD", price: "1", priceUsd: "0.10" },',
    '  { currency: "KAS", price: "0.1" },',
    '  { currency: "KAS", price: "" },',
    '  { currency: "USD", price: "1", priceUsd: "abc" },',
    "];",
    'console.log(JSON.stringify(cases.map((props) => server.renderToStaticMarkup(createElement(Preview, props)).replace(/<[^>]+>/g, ""))));',
  ].join("\n");
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  const out = spawnSync(resolve(root, "node_modules/.bin/tsx"), ["--input-type=module", "-e", code], { cwd: root, env, encoding: "utf8" });
  assert.equal(out.status, 0, out.stderr);
  const pages = JSON.parse(out.stdout);
  assert.ok(pages[0].includes("On a direct call, you keep 0.4 KAS after a platform fee of 0.2 KAS."));
  assert.ok(pages[0].includes("If the buyer pays with the exact scheme, you keep the full price of 0.6 KAS with no platform fee."));
  assert.ok(pages[1].includes("If the buyer pays with the exact scheme, you keep the full KAS equivalent of $0.10 with no platform fee."));
  for (const page of pages.slice(2)) assert.doesNotMatch(page, /If the buyer pays with the exact scheme/);
});
