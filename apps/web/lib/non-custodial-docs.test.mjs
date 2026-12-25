import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { getDocMarkdownForSlug, llmsFullTxt } from "./docs-markdown.ts";
import { llmsTxt } from "./seo.ts";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const REPO_ROOT = resolve(WEB_ROOT, "..", "..");
const readWeb = (rel) => readFileSync(resolve(WEB_ROOT, rel), "utf8");

const OUTDATED = [
  /KasGate (mainnet |testnet[- ]10 )?settlement address/i,
  /Facilitator routes/i,
  /Sequencer verifies/i,
  /KasGate wallet/i,
];

const PARTNER_NAMES = /changenow|changelly|topper|guardarian|transak|moonpay|simplex|stealthex|letsexchange|exolix|godex|fixedfloat|sideshift/i;

function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    if (name === "node_modules" || name === ".next" || name.startsWith(".")) continue;
    const full = join(dir, name);
    if (statSync(full).isDirectory()) walk(full, out);
    else if (/\.(tsx?|mjs|md|txt|json)$/.test(name)) out.push(full);
  }
  return out;
}

function legalSources() {
  return walk(resolve(WEB_ROOT, "app/legal")).map((f) => [f, readFileSync(f, "utf8")]);
}

test("outdated custodial Pay wording never reappears in /docs/pay, /docs/pay.md, /llms-full.txt, /llms.txt or /legal", () => {
  const sources = [
    ["apps/web/app/docs/pay/page.tsx", readWeb("app/docs/pay/page.tsx")],
    ...legalSources(),
  ];
  for (const isTestnet of [false, true]) {
    const label = isTestnet ? "testnet" : "mainnet";
    sources.push(["/docs/pay.md (" + label + ")", getDocMarkdownForSlug("pay", isTestnet)]);
    sources.push(["/llms-full.txt (" + label + ")", llmsFullTxt(isTestnet)]);
    sources.push(["/llms.txt (" + label + ")", llmsTxt(isTestnet)]);
  }
  assert.ok(legalSources().length >= 5, "legal pages found");
  for (const [name, text] of sources) {
    assert.ok(typeof text === "string" && text.length > 0, name + " has content");
    for (const re of OUTDATED) assert.doesNotMatch(text, re, name + " must not contain " + re);
  }
});

test("sitewide web source and README carry no KasGate settlement address or facilitator payout wording", () => {
  const files = [...walk(resolve(WEB_ROOT, "app")), ...walk(resolve(WEB_ROOT, "components")), ...walk(resolve(WEB_ROOT, "lib")), resolve(REPO_ROOT, "README.md")];
  for (const f of files) {
    if (/\.test\.(mjs|ts)$/.test(f)) continue;
    const text = readFileSync(f, "utf8");
    assert.doesNotMatch(text, /KasGate (mainnet |testnet[- ]10 )?settlement address/i, f);
    assert.doesNotMatch(text, /Facilitator routes the payout/i, f);
  }
});

test("/docs/pay and /docs/pay.md describe the non custodial swap partner one time deposit address flow", () => {
  const page = readWeb("app/docs/pay/page.tsx");
  assert.ok(page.includes("instant swap partner&apos;s one time"), "/docs/pay names the instant swap partner one time deposit address");
  assert.ok(page.includes("sends KAS straight to your own"), "/docs/pay says Direct KAS goes straight to the merchant address");
  assert.ok(page.includes("delivers the locked USDC or USDT straight to your destination address"), "/docs/pay says the swap partner pays the merchant directly");
  assert.ok(page.includes("KasGate never takes a deposit or holds merchant or buyer funds."), "/docs/pay states KasGate never takes a deposit");
  assert.doesNotMatch(page, PARTNER_NAMES, "/docs/pay never names a swap or fiat partner");

  for (const isTestnet of [false, true]) {
    const md = getDocMarkdownForSlug("pay", isTestnet);
    const prefix = isTestnet ? "kaspatest:" : "kaspa:";
    assert.ok(md.includes("## How the money moves (non custodial)"), "pay md has the money moves section");
    assert.ok(md.includes("instant swap partner's one time `" + prefix + "` deposit address"), "pay md uses the network deposit prefix");
    assert.ok(md.includes("the buyer sends KAS straight to the merchant's own `" + prefix + "` address"), "pay md Direct KAS goes to the merchant");
    assert.ok(md.includes("delivers the locked USDC or USDT directly to the merchant's destination address"), "pay md swap partner pays the merchant directly");
    assert.ok(md.includes("KasGate never takes a deposit or holds merchant or buyer funds."), "pay md states KasGate never takes a deposit");
    assert.doesNotMatch(md, PARTNER_NAMES, "pay md never names a swap or fiat partner");

    const full = llmsFullTxt(isTestnet);
    assert.ok(full.includes("instant swap partner's one time `" + prefix + "` deposit address"), "llms-full includes the pay md flow");
    const llms = llmsTxt(isTestnet);
    assert.ok(llms.includes("instant swap partner's one time " + prefix + " deposit address"), "llms.txt describes the swap partner deposit flow");
    assert.doesNotMatch(llms, PARTNER_NAMES, "llms.txt never names a swap or fiat partner");
  }
});

test("updated non custodial copy has no em dashes, en dashes or prose hyphens", () => {
  const page = readWeb("app/docs/pay/page.tsx");
  const start = page.indexOf("How the money moves");
  const section = page.slice(start, page.indexOf("window.KasGatePay API", start));
  const md = getDocMarkdownForSlug("pay", false);
  const mdSection = md.slice(md.indexOf("## How the money moves"), md.indexOf("## One Line Embed"));
  const llmsMain = llmsTxt(false).split("\n").filter((l) => /money moves|instant swap partner|locked USDC/.test(l)).join("\n");
  const llmsTest = llmsTxt(true).split("\n").filter((l) => /money moves/.test(l)).join("\n");
  for (const [name, text] of [["docs pay section", section], ["pay md section", mdSection], ["llms mainnet", llmsMain], ["llms testnet", llmsTest]]) {
    assert.ok(text.length > 0, name + " present");
    assert.doesNotMatch(text, /[\u2014\u2013]/, name + " has no em or en dash");
    const prose = text.replace(/\{[^}]*\}/g, " ").replace(/kasgate-receipt-v1/g, " ").replace(/<[^>]+>/g, " ").replace(/`[^`]*`/g, " ").replace(/className="[^"]*"/g, " ");
    assert.doesNotMatch(prose, /[A-Za-z]-[A-Za-z]/, name + " has no prose hyphen");
    assert.doesNotMatch(text, /\bv2\b/i, name + " has no v2 label");
  }
});
