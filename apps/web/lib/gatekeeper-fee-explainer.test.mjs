import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { gatekeeperPaymentLine, getDocMarkdownForSlug, llmsFullTxt } from "./docs-markdown.ts";
import { llmsTxt } from "./seo.ts";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(resolve(root, p), "utf8");

// Mirrors apps/gateway/app/schemas.py compute_fee_split at 100 bps with the 0.2 KAS floor (MIN_OUTPUT_SOMPI = 20_000_000).
const MIN_FEE_SOMPI = 20_000_000n;
function gatekeeperFeeSompi(priceSompi) {
  const pct = (priceSompi * 100n + 9_999n) / 10_000n;
  return pct > MIN_FEE_SOMPI ? pct : MIN_FEE_SOMPI;
}

const fees = read("app/legal/fees/page.tsx");
const gatekeeperSection = fees.slice(fees.indexOf('id: "gatekeeper"'), fees.indexOf('id: "kasrelay"'));

test("gateway fee split: 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee", () => {
  const price = 60_000_000n;
  const fee = gatekeeperFeeSompi(price);
  assert.equal(fee, 20_000_000n);
  assert.equal(price - fee, 40_000_000n);
  // 1% reaches the 0.2 KAS minimum at 20 KAS; above it the percentage, rounded up to a whole sompi, applies.
  assert.equal(gatekeeperFeeSompi(2_000_000_000n), 20_000_000n);
  assert.equal(gatekeeperFeeSompi(2_000_000_001n), 20_000_001n);
  const schemas = readFileSync(resolve(root, "../gateway/app/schemas.py"), "utf8");
  assert.ok(schemas.includes("pct_fee = (total_sompi * fee_bps + BPS_DENOMINATOR - 1) // BPS_DENOMINATOR"));
  assert.ok(schemas.includes("fee = max(pct_fee, floor)"));
});

test("/legal/fees explains the GateKeeper and 402 fee", () => {
  for (const fact of [
    "Platform fee = max(ceil(1% of the price), 0.2 KAS).",
    "rounded up to a whole sompi",
    "The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1",
    ">kaspa-exact-v1</code>",
    "output 0 goes to the owner",
    "output 1 goes to the KasGate treasury",
    ">kaspa-utxo</code>",
    ">amount_sompi</code>",
    ">facilitator_fee</code>",
    "identifying amount under 0.01 KAS to the owner",
    "KasGate uses no third party facilitator",
    ">exact</code> scheme (x402 <code>v2</code>) carries no platform fee",
    "Worked example: a 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee.",
    "network fees are passed on at cost",
    "These are the Mainnet rules. Testnet matches them when requests send <code",
    ">X-KasGate-Fee-Version: 2</code>",
  ]) {
    assert.ok(gatekeeperSection.includes(fact), "fees page GateKeeper section missing: " + fact);
  }
  assert.doesNotMatch(gatekeeperSection, /small flat minimum/);
  assert.doesNotMatch(gatekeeperSection, /KasRelay|swap/i);
});

const surfaces = () => {
  const out = [];
  for (const isTestnet of [true, false]) {
    const label = isTestnet ? "testnet" : "mainnet";
    out.push(["/llms.txt " + label, llmsTxt(isTestnet)]);
    out.push(["/llms-full.txt " + label, llmsFullTxt(isTestnet)]);
    out.push(["/docs/gatekeeper.md " + label, getDocMarkdownForSlug("gatekeeper", isTestnet)]);
    out.push(["/docs/any-language.md " + label, getDocMarkdownForSlug("any-language", isTestnet)]);
  }
  for (const p of ["app/legal/fees/page.tsx", "app/quickstart/page.tsx", "app/docs/gatekeeper/page.tsx", "app/docs/any-language/page.tsx", "lib/docs-catalog.ts"]) {
    out.push([p, read(p)]);
  }
  return out;
};

const VAULT_PREFERENCE_LINE = "Direct Kaspa L1 from the 0.6 KAS minimum. Below 20 KAS, the GateKeeper client pays from a funded vault or prepaid balance first when one exists.";

function assertNoVaultClaim(name, text) {
  assert.doesNotMatch(text, /prepaid vaults/i, name + " still mentions prepaid vaults");
  assert.doesNotMatch(text, /vault[\s-]+batched/i, name + " describes payments as vault batched");
  assert.doesNotMatch(text, /(below|under|from) 20 KAS[^.]{0,80}(vault|prepaid)/i, name + " ties calls under 20 KAS to prepaid vaults");
  assert.ok(!text.includes(VAULT_PREFERENCE_LINE), name + " should stay short and omit the vault preference line");
}

test("fee copy is consistent and never says calls under 20 KAS use prepaid vaults", () => {
  for (const [name, text] of surfaces()) {
    assert.ok(text, name + " missing");
    assert.doesNotMatch(text, /prepaid vaults/i, name + " still mentions prepaid vaults");
    const routing = (name.includes("/docs/gatekeeper") || name.includes("/llms-full.txt")) ? text.replaceAll(VAULT_PREFERENCE_LINE, "") : text;
    assert.doesNotMatch(routing, /(below|under) 20 KAS[^.]{0,80}(vault|prepaid)/i, name + " ties calls under 20 KAS to prepaid vaults");
  }
  for (const [name, text] of surfaces()) {
    if (name === "lib/docs-catalog.ts") continue;
    assert.ok(text.includes("max(ceil(1% of the price), 0.2 KAS)"), name + " missing the fee formula");
    assert.ok(text.includes("0.4 KAS to the owner and 0.2 KAS as the fee"), name + " missing the worked example");
    assert.ok(text.includes("/legal/fees"), name + " does not link /legal/fees");
  }
  const how = read("components/how-it-works-switcher.tsx");
  assert.doesNotMatch(how, /For calls under 20 KAS/);
});

test("GateKeeper docs and llms-full.txt describe optional vault or prepaid payment on Testnet only", () => {
  const vaultSentence = "Below 20 KAS, the GateKeeper client pays from a funded vault or prepaid balance first when one exists.";
  for (const isTestnet of [true, false]) {
    const label = isTestnet ? "testnet" : "mainnet";
    const expected = isTestnet ? VAULT_PREFERENCE_LINE : "Direct Kaspa L1 from the 0.6 KAS minimum.";
    const source = read("app/docs/gatekeeper/page.tsx");
    assert.ok(source.includes("{gatekeeperPaymentLine(IS_TESTNET)}"), "/docs/gatekeeper uses the network aware payment line");
    const page = gatekeeperPaymentLine(isTestnet);
    assert.equal(page, expected, "/docs/gatekeeper " + label);

    for (const [name, text] of [
      ["/docs/gatekeeper", page],
      ["/docs/gatekeeper.md", getDocMarkdownForSlug("gatekeeper", isTestnet)],
      ["/llms-full.txt", llmsFullTxt(isTestnet)],
    ]) {
      assert.ok(text, name + " " + label + " missing");
      assert.ok(text.includes(expected), name + " " + label + " missing: " + expected);
      assert.equal(text.includes(vaultSentence), isTestnet, name + " vault sentence " + label);
    }
    assertNoVaultClaim("/llms.txt " + label, llmsTxt(isTestnet));
  }
  const homepage = read("app/developers/page.tsx");
  assertNoVaultClaim("homepage", homepage);
  assert.ok(homepage.includes('body: "Pay per call metering and HTTP 402 micropayments for APIs and agents."'), "homepage GateKeeper description");
  assertNoVaultClaim("homepage how it works", read("components/how-it-works-switcher.tsx"));
  assertNoVaultClaim("docs catalog", read("lib/docs-catalog.ts"));
});

test("homepage how it works switcher shows the vault tab on Testnet only", () => {
  for (const isTestnet of [true, false]) {
    const code = [
      'import { createElement } from "react";',
      'import { createRequire } from "node:module";',
      'const req = createRequire(process.cwd() + "/package.json");',
      'const server = req("react-dom/server");',
      'globalThis.React = req("react");',
      'const mod = await import("./components/how-it-works-switcher.tsx");',
      'const Switcher = mod.HowItWorksSwitcher ?? mod.default?.HowItWorksSwitcher;',
      'console.log(server.renderToStaticMarkup(createElement(Switcher)));',
    ].join("\n");
    const env = { ...process.env, NEXT_PUBLIC_KASPA_NETWORK: isTestnet ? "kaspa:testnet-10" : "kaspa:mainnet" };
    delete env.NODE_OPTIONS;
    const out = spawnSync(resolve(root, "node_modules/.bin/tsx"), ["--input-type=module", "-e", code], { cwd: root, env, encoding: "utf8" });
    assert.equal(out.status, 0, out.stderr);
    const html = out.stdout;
    assert.ok(html.includes("Direct Kaspa L1 from the 0.6 KAS minimum."), "direct L1 summary");
    assert.ok(html.includes('data-how-panel="direct"'), "direct L1 panel");
    assert.doesNotMatch(html, /20 KAS|each tiny call stays cheap/);
    if (isTestnet) {
      assert.ok(html.includes('role="tablist"'));
      assert.ok(html.includes('data-how-tab="direct"'));
      assert.ok(html.includes('data-how-tab="vault"'));
      assert.ok(html.includes('role="tabpanel"'));
    } else {
      assert.doesNotMatch(html, /data-how-tab|role="tablist"|role="tab"|role="tabpanel"|Micro[- ]Call Vault|vault/i);
      assert.ok(html.includes("Direct L1 Call"));
      assert.equal((html.match(/data-how-step=/g) || []).length, 3);
    }
  }
});

test("new GateKeeper fee copy is clean: no dashes in prose, no Beta or version words outside code", () => {
  const chunks = [
    gatekeeperSection,
    VAULT_PREFERENCE_LINE,
    ...surfaces().filter(([n]) => n.includes(".md") || n.includes("llms")).map(([, t]) =>
      t.split("\n").filter((l) => l.includes(VAULT_PREFERENCE_LINE) || /legal\/fees#gatekeeper|Platform fee = max|0\.4 KAS to the owner/.test(l)).join("\n"),
    ),
  ];
  for (const chunk of chunks) {
    const prose = chunk
      .replace(/<code[^>]*>[\s\S]*?<\/code>/g, " ")
      .replace(/`[^`]*`/g, " ")
      .replace(/[a-zA-Z-]+="[^"]*"/g, " ")
      .replace(/href="[^"]*"/g, " ")
      .replace(/https?:\/\/\S+/g, " ")
      .replace(/\{\/\*[^]*?\*\/\}/g, " ");
    assert.doesNotMatch(prose, /[\u2013\u2014]/, "dash character in fee copy");
    assert.doesNotMatch(prose, /\w-\w/, "hyphen in fee prose: " + (prose.match(/\S*-\S*/) || [""])[0]);
    assert.doesNotMatch(prose, /\b(beta|v2)\b/i, "Beta or v2 in fee prose");
    assert.doesNotMatch(prose, /change" + "now|facilitator fee of a third/i);
  }
});
