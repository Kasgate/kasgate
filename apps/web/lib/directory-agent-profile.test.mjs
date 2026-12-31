import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");

const base = {
  slug: "research-agent",
  name: "Research agent",
  description: "Finds research.",
  category: "ai",
  agent_roles: [],
  merchant_display_name: "Seller",
  pay_to: "kaspa:qexample",
  price_currency: "KAS",
  price_sompi: "175000000",
  price_kas: "1.75",
  price_usd_micros: null,
  price_usd: null,
  allowed_methods: ["GET"],
  proxy_url: "https://gw.example.com/p/research-agent",
  example_url: "https://gw.example.com/p/research-agent",
  free_trial_calls: 3,
};

function render(entries, network = "kaspa:mainnet") {
  const code = [
    'const { createElement } = require("react");',
    'globalThis.React = require("react");',
    'const Module = require("module");',
    'const load = Module._load;',
    'Module._load = function(name, ...rest) {',
    '  if (name === "next/navigation") return {',
    '    useRouter: () => ({ replace() {}, push() {} }),',
    '    usePathname: () => "/directory",',
    '    useSearchParams: () => new URLSearchParams(),',
    '  };',
    '  return load.call(this, name, ...rest);',
    '};',
    'const { renderToStaticMarkup } = require("react-dom/server");',
    'const { DirectoryExplorer } = require("./components/directory-explorer.tsx");',
    'const entries = ' + JSON.stringify(entries) + ';',
    'console.log(JSON.stringify(entries.map((e) => renderToStaticMarkup(createElement(DirectoryExplorer, { entries: [e] })))));',
  ].join("\n");
  const env = { ...process.env, NEXT_PUBLIC_KASPA_NETWORK: network };
  delete env.NODE_OPTIONS;
  const out = spawnSync(resolve(root, "node_modules/.bin/tsx"), ["-e", code], { cwd: root, env, encoding: "utf8" });
  assert.equal(out.status, 0, out.stderr);
  return JSON.parse(out.stdout);
}

test("profile only agents hide price and example request on both networks", () => {
  for (const network of ["kaspa:mainnet", "kaspa:testnet-10"]) {
    const [profile] = render([{ ...base, listing_type: "agent", visibility: "public", chargeable: false }], network);
    assert.match(profile, /Profile only\. This agent is not charged through KasGate\./);
    assert.doesNotMatch(profile, /data-directory-sompi|data-directory-example-url|Example request URL|1\.75|gw\.example\.com\/p\/research-agent/);
    assert.match(profile, /data-directory-agent-badge/);
  }
});

test("chargeable and legacy listings keep their price and example request", () => {
  const pages = render([
    { ...base, listing_type: "agent", visibility: "public", chargeable: true },
    { ...base, listing_type: "agent", visibility: "public" },
    { ...base, listing_type: "api" },
    { ...base },
  ]);
  for (const page of pages) {
    assert.match(page, /data-directory-sompi/);
    assert.match(page, /data-directory-example-url/);
    assert.match(page, /1\.75/);
    assert.doesNotMatch(page, /data-directory-profile-only/);
  }
});

test("directory shows reputation.score when present and New only when there is no score", () => {
  const rep = { success_rate: 1, paid_calls_30d: 0, distinct_payers_30d: 0, tenure_days: 0, updated_at: "2026-12-31T17:56:49Z" };
  const [scored, zero, fresh] = render([
    { ...base, reputation: { ...rep, score: 87 }, reputation_score: 100 },
    { ...base, reputation: { ...rep, score: 0 }, reputation_score: 100 },
    { ...base, reputation: { ...rep, score: null }, reputation_score: 100 },
  ]);
  assert.match(scored, /aria-label="Reputation score 87 out of 100/);
  assert.match(scored, />87</);
  assert.doesNotMatch(scored, />New</);
  assert.match(zero, /aria-label="Reputation score 0 out of 100/);
  assert.doesNotMatch(zero, />New</);
  assert.match(fresh, />New</);
  assert.doesNotMatch(fresh, /Reputation score \d+ out of 100/);
});
