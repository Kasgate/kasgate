import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { readFileSync } from "node:fs";
import {
  COMING_SOON_RAIL_IDS,
  LIVE_SETTLEMENT_RAIL_IDS,
  MAINNET_BETA_RAILS_TEXT,
  OFFERED_SETTLEMENT_RAILS,
  RAIL_PICKER_RAILS,
  KUSDT_TILE,
  checkCreateSessionRequest,
  isKusdtIdentifier,
  getRail,
  isComingSoonRail,
  railLaunchStatus,
} from "./kasgate-pay.ts";
import { COMING_SOON_CHECKOUT_RAILS, SELECTABLE_CHECKOUT_RAILS } from "./kasgate-pay-stablecoin.ts";
import { KASGATE_PAY_AUTO_JS, kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";

const COMING_SOON = []; // USDT on Base is live; no stablecoin rail is coming soon.
const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("launch rails: Direct KAS and all four stablecoin rails (incl. USDT on Base) are live; Tron and USDC on Solana are removed", () => {
  assert.deepEqual([...LIVE_SETTLEMENT_RAIL_IDS], ["kas:kaspa", "usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"]);
  assert.deepEqual([...COMING_SOON_RAIL_IDS], COMING_SOON);
  assert.deepEqual(RAIL_PICKER_RAILS.map((r) => r.id), ["kas:kaspa", "usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"]);
  assert.deepEqual(RAIL_PICKER_RAILS.map((r) => railLaunchStatus(r.id)), ["live", "live", "live", "live", "live"]);
  assert.equal(isComingSoonRail("usdt:base"), false);
  assert.equal(railLaunchStatus("usdt:trc20"), "retired");
  assert.equal(railLaunchStatus("usdc:solana"), "retired");
  assert.ok(!RAIL_PICKER_RAILS.some((r) => r.id === "usdt:trc20" || r.id === "usdc:solana"));
  assert.equal(OFFERED_SETTLEMENT_RAILS.length, 5);
  // USDC on Base is the only USDC option.
  assert.deepEqual(RAIL_PICKER_RAILS.filter((r) => r.id.startsWith("usdc:")).map((r) => r.id), ["usdc:base"]);
  assert.match(MAINNET_BETA_RAILS_TEXT, /^Direct KAS, USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana live for Mainnet Beta\.$/);
});

test("dashboard: selectable checkout rails are Direct KAS and USDC on Base; three coming-soon USDT rails are display-only", () => {
  assert.deepEqual(SELECTABLE_CHECKOUT_RAILS.map((r) => r.id), ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"]);
  assert.deepEqual(COMING_SOON_CHECKOUT_RAILS.map((r) => r.label), []);
  const panel = src("components/stablecoin-settlement-panel.tsx");
  assert.match(panel, /COMING_SOON_CHECKOUT_RAILS\.map/);
  assert.match(panel, /data-rail-status="coming_soon"[\s\S]*?disabled/);
  assert.match(panel, /Coming soon/);
  // Coming-soon buttons carry no onClick, so they can never change the selected rail.
  const block = panel.slice(panel.indexOf("COMING_SOON_CHECKOUT_RAILS.map"), panel.indexOf("))}", panel.indexOf("COMING_SOON_CHECKOUT_RAILS.map")));
  assert.ok(!block.includes("onClick") && !block.includes("setRail"));
});

test("/pay sandbox and docs rail table render coming-soon rails disabled with a status", () => {
  const sandbox = src("components/kasgate-pay-sandbox.tsx");
  assert.match(sandbox, /RAIL_PICKER_RAILS\.map/);
  assert.match(sandbox, /disabled=\{soon\}/);
  assert.match(sandbox, /if \(!soon\) selectRail\(r\.id\)/);
  assert.match(sandbox, /if \(isComingSoonRail\(id\)\) return;/);
  assert.match(sandbox, /Coming soon/);
  const docs = src("app/docs/pay/page.tsx");
  assert.match(docs, /RAIL_PICKER_RAILS\.map/);
  assert.match(docs, /Coming soon<\/span>/);
  assert.match(docs, /Live<\/span>/);
  assert.match(docs, /Direct KAS, USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana are live\./);
  assert.match(src("app/docs/page.tsx"), /Get paid in Direct KAS, USDC, or USDT across supported chains/);
  assert.ok(!src("app/docs/page.tsx").includes("six settlement rails"));
});

test("pay sessions: USDT on Base is live and accepted; retired rails are still refused", () => {
  const base = { merchant_id: "demo-store", amount_usd: "29.00", demo: true };
  for (const [asset, chain] of [["USDT", "base"], [" usdt", "BASE "]]) {
    const r = checkCreateSessionRequest({ ...base, settlement_asset: asset, settlement_chain: chain, settlement_address: getRail("usdt:base").sampleAddress });
    assert.equal(r.ok, true, "usdt:base is live: " + JSON.stringify(r));
  }
  for (const [asset, chain] of [["USDC", "solana"], [" usdc", "SOLANA "]]) {
    const removed = checkCreateSessionRequest({ ...base, settlement_asset: asset, settlement_chain: chain, settlement_address: getRail("usdc:solana").sampleAddress });
    assert.equal(removed.ok, false, "usdc:solana is removed");
    assert.equal(removed.code, "unsupported_rail");
    assert.match(removed.error, /no longer offered/);
  }
  const live = checkCreateSessionRequest({ ...base, settlement_asset: "USDC", settlement_chain: "base", settlement_address: getRail("usdc:base").sampleAddress });
  assert.equal(live.ok, true);
  const kas = checkCreateSessionRequest({ ...base, settlement_asset: "KAS", settlement_chain: "kaspa", settlement_address: getRail("kas:kaspa").sampleAddress });
  assert.equal(kas.ok, true);
});

test("no Tron or Ethereum L1 rail is offered anywhere in the rail pickers", () => {
  const ids = [...RAIL_PICKER_RAILS.map((r) => r.id), ...COMING_SOON_CHECKOUT_RAILS.map((r) => r.id), ...SELECTABLE_CHECKOUT_RAILS.map((r) => r.id)];
  for (const id of ids) assert.ok(!/tron|trc20|eth/i.test(id), id);
  for (const r of [...RAIL_PICKER_RAILS, ...COMING_SOON_CHECKOUT_RAILS]) assert.ok(!/tron|ethereum/i.test(r.label), r.label);
  const soonBlock = KASGATE_PAY_AUTO_JS.slice(KASGATE_PAY_AUTO_JS.indexOf("var COMING_SOON_RAILS"), KASGATE_PAY_AUTO_JS.indexOf("var COMING_SOON_TEXT"));
  assert.ok(!/tron|trc20|eth/i.test(soonBlock));
});

// ---------------------------------------------------------------- auto.js (vm + fake DOM)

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


function loadAutoJs(responder, attrs = {}, origin = "https://shop.example") {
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
const EVM = getRail("usdc:base").sampleAddress;
const PAY_CONFIG = { network: "kaspa:testnet-10", sandbox_enabled: true, script_url: "x", kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle", supported_rails: ["kas:kaspa", "usdc:base", ...COMING_SOON] };
const sheetOf = (body) => findAll(body, (n) => n.hasAttribute("data-kasgate-pay-sheet"))[0];
const railBtn = (root, id) => findAll(root, (n) => n.getAttribute("data-kasgate-rail") === id)[0];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

test("auto.js checkout: Direct KAS and all four stablecoin rails (incl. USDT on Base) are selectable; only kUSDT is disabled", async () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  const group = findAll(root, (n) => n.hasAttribute("data-kasgate-rail-selector"))[0];
  const buttons = findAll(group, (n) => n.hasAttribute("data-kasgate-rail"));
  assert.deepEqual(buttons.map((b) => b.getAttribute("data-kasgate-rail")), ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt", "kusdt:kaspa"]);
  for (const id of ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"]) {
    const b = railBtn(root, id);
    assert.equal(b.hasAttribute("disabled"), false, id);
    assert.notEqual(b.getAttribute("data-kasgate-rail-status"), "coming_soon");
  }
  assert.equal(railBtn(root, "tron:usdt"), undefined);
  const base = railBtn(root, "base:usdt");
  assert.ok(!/Coming soon/.test(base.textContent), base.textContent);
  base.click();
  await sleep(10);
  assert.equal(railBtn(root, "base:usdt").getAttribute("aria-checked"), "true");
  api.close();
});

test("auto.js checkout: a merchant embed naming USDT on Base is payable, not refused as coming soon", async () => {
  for (const variant of ["usdt:base", "USDT:BASE", "  usdt:base "]) {
    const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]), {
      "data-settlement": variant,
      "data-address": getRail("usdt:base").sampleAddress,
    });
    api.openCheckout({ amount: "49.99", item: "Hoodie" });
    await sleep(30);
    assert.equal(findAll(sheetOf(body), (n) => /is coming soon\. This merchant/.test(n._text || "")).length, 0, variant);
    api.close();
  }
});

test("dashboard: endpoint settlement labels are Direct L1 from 20 KAS, Vault-batched below", async () => {
  const { settlementRouteLabel, VAULT_THRESHOLD_SOMPI } = await import("./settlement-route.ts");
  assert.equal(VAULT_THRESHOLD_SOMPI, 2_000_000_000n);
  assert.equal(settlementRouteLabel({ price_currency: "KAS", price_sompi: "2000000000", pricing_mode: "flat" }), "Direct L1");
  assert.equal(settlementRouteLabel({ price_currency: "KAS", price_sompi: "1999999999", pricing_mode: "flat" }), "Vault-batched");
  assert.equal(settlementRouteLabel({ price_currency: "USD", price_sompi: null }), null);
  assert.equal(settlementRouteLabel({ price_currency: "KAS", price_sompi: "abc" }), null);
});

test("homepage and nav use the approved layout copy", () => {
  const home = src("app/page.tsx");
  assert.ok(home.includes("Accept KAS, USDC &amp; USDT") && home.includes("Monetize an API"));
  assert.ok(home.includes("min-h-[44px] w-full") && home.includes("sm:w-auto"));
  for (const s of ["GateKeeper / 402", "LIVE", "Explore GateKeeper →", "Explore KasGate Pay →", "View specs →", "data-fee-kasrelay"]) assert.ok(home.includes(s), s);
  assert.ok(!/coming soon/i.test(home), "homepage has no stale coming soon copy");
  assert.ok(home.includes("0.2 KAS min fee output · 0.41 KAS min vault close · L1 network fees at cost · Stablecoin swap spreads itemized separately."));
  assert.ok(home.includes("Non-Custodial Payments &amp; Pay-Per-Call APIs for Kaspa") && home.includes("Non Custodial Payments &amp; Pay Per Call APIs for Kaspa"));
  assert.ok(!home.includes("1:1 stablecoin settlement on Kaspa L1"), "Pay card must not claim L1 stablecoin settlement");
  const payCard = home.slice(home.indexOf('id: "kasgate-pay"'), home.indexOf('id: "kasrelay"'));
  assert.ok(payCard.includes("KasGate Pay") && !/beta/i.test(payCard), "KasGate Pay card shows no Beta badge");
  assert.ok(!home.includes('badge: "BETA"'), "homepage KasGate Pay card has no BETA badge");
  const how = src("components/how-it-works-switcher.tsx");
  assert.ok(how.includes('label: "Direct L1 Call"') && how.includes('label: "Micro-Call Vault"'));
  for (const s of ["1. API Call Initiated", "2. Immediate L1 Settlement", "3. Data Delivered", "1. Vault Funded Once", "2. Off-Chain Metering", "3. Batched L1 Settlement"]) assert.ok(how.includes(s), s);
  const chrome = src("components/site-chrome.tsx");
  assert.ok(chrome.includes('"testnet beta · Kaspa testnet-10"') && chrome.includes('"Live on Kaspa mainnet"'));
  assert.ok(chrome.includes('Kas<span className="text-[#49eacb]">Gate</span>'), "logo wordmark colour unchanged");
  const nav = src("lib/site-nav.ts");
  for (const s of ["GateKeeper", "KasGate Pay", "Quickstart", "Agent Quickstart", "OpenAPI spec", "Docs", "Directory", "Beta Guide", "Dashboard"]) assert.ok(nav.includes('"' + s + '"'), s);
  assert.ok(src("components/site-chrome.tsx").includes("Get Started"));
  const dash = src("components/dashboard-client.tsx");
  assert.ok(dash.includes("data-dashboard-nav") && dash.includes("lg:flex-col"));
});

test("auto.js checkout (Testnet 10): the kUSDT tile is enabled and experimental, and an embed naming kUSDT is not refused", async () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const k = railBtn(sheetOf(body), "kusdt:kaspa");
  assert.ok(k, "kUSDT tile rendered");
  assert.equal(k.hasAttribute("disabled"), false);
  assert.equal(k.getAttribute("data-kasgate-rail-status"), "experimental");
  assert.ok(k.textContent.includes("kUSDT on Kaspa L1 \u00b7 Testnet 10 experimental"), k.textContent);
  api.close();
  for (const settlement of ["kusdt:kaspa", " KASPA:KUSDT", "KUSDT"]) {
    const t = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]), { "data-settlement": settlement });
    t.api.openCheckout({ amount: "49.99", item: "Hoodie" });
    await sleep(30);
    const text = sheetOf(t.body).textContent;
    assert.doesNotMatch(text, /kUSDT on Kaspa L1 is coming soon/, settlement);
    t.api.close();
  }
});

// ---------------------------------------------------------------- kUSDT on Kaspa L1 (Testnet 10 experimental)
const KUSDT_VARIANTS = [
  ["KUSDT", "kaspa"],
  ["kusdt", "KASPA"],
  ["kusdt", "kaspa"],
  ["KUSDT", "kaspa "],
  [" KUSDT ", "Kaspa"],
];
// Pairs that merely name kUSDT but are not exactly KUSDT on kaspa (reversed aliases, other chains).
const KUSDT_INVALID_PAIRS = [
  [" kaspa ", "kusdt"],
  ["KASPA", " KUSDT "],
  ["KUSDT", "ethereum"],
  ["KUSDT", "base"],
  ["KUSDT", "kaspa:kusdt"],
  ["kas:kaspa", "kusdt"],
];

test("kUSDT: new checkout sessions naming kUSDT are accepted on Testnet 10 and refused on Mainnet (422 unsupported_rail)", () => {
  const saved = process.env.NEXT_PUBLIC_KASPA_NETWORK;
  const base = { merchant_id: "demo-store", amount_usd: "29.00", demo: true, settlement_address: getRail("kas:kaspa").sampleAddress };
  try {
    for (const net of [undefined, "kaspa:testnet-10", "testnet-10"]) {
      if (net === undefined) delete process.env.NEXT_PUBLIC_KASPA_NETWORK; else process.env.NEXT_PUBLIC_KASPA_NETWORK = net;
      for (const [settlement_asset, settlement_chain] of KUSDT_VARIANTS) {
        const r = checkCreateSessionRequest({ ...base, settlement_asset, settlement_chain });
        assert.equal(r.ok, true, String(net) + " " + settlement_asset + ":" + settlement_chain);
        assert.equal(r.value.settlement_asset, "KUSDT");
        assert.equal(r.value.settlement_chain, "kaspa");
      }
      const bad = checkCreateSessionRequest({ ...base, settlement_asset: "KUSDT", settlement_chain: "kaspa", settlement_address: getRail("usdc:base").sampleAddress });
      assert.equal(bad.ok, false, "kUSDT needs a kaspatest: merchant address");
      for (const [settlement_asset, settlement_chain] of KUSDT_INVALID_PAIRS) {
        const r = checkCreateSessionRequest({ ...base, settlement_asset, settlement_chain });
        assert.equal(r.ok, false, String(net) + " invalid kUSDT pair " + settlement_asset + ":" + settlement_chain);
        assert.equal(r.code, "unsupported_rail");
      }
    }
    for (const net of ["kaspa:mainnet", "mainnet", "testnet-11", "kaspa:devnet", "", "garbage"]) {
      process.env.NEXT_PUBLIC_KASPA_NETWORK = net;
      for (const [settlement_asset, settlement_chain] of KUSDT_VARIANTS) {
        const r = checkCreateSessionRequest({ ...base, settlement_asset, settlement_chain });
        assert.equal(r.ok, false, net + " " + settlement_asset + ":" + settlement_chain);
        assert.equal(r.code, "unsupported_rail");
        assert.match(r.error, /kusdt:kaspa \(kUSDT on Kaspa L1\) is coming soon on Mainnet;/);
      }
    }
  } finally {
    if (saved === undefined) delete process.env.NEXT_PUBLIC_KASPA_NETWORK; else process.env.NEXT_PUBLIC_KASPA_NETWORK = saved;
  }
  for (const id of ["kusdt:kaspa", " KASPA:KUSDT", "kusdt "]) assert.equal(isKusdtIdentifier(id), true, id);
  assert.equal(isKusdtIdentifier("usdt:kaspa"), false);
  const live = checkCreateSessionRequest({ ...base, settlement_asset: "USDC", settlement_chain: "base", settlement_address: getRail("usdc:base").sampleAddress });
  assert.equal(live.ok, true);
});

test("kUSDT: tile is rendered after the other rails everywhere, with status that follows the network", () => {
  assert.equal(KUSDT_TILE.id, "kusdt:kaspa");
  assert.ok(["Testnet 10 experimental", "Coming soon on Mainnet"].includes(KUSDT_TILE.status), KUSDT_TILE.status);
  assert.equal(KUSDT_TILE.disabled, !KUSDT_TILE.enabled);
  for (const file of ["components/kasgate-pay-sandbox.tsx", "components/stablecoin-settlement-panel.tsx", "app/docs/pay/page.tsx"]) {
    const text = src(file);
    assert.match(text, /KUSDT_TILE/, file);
    assert.match(text, /data-rail(-row)?=\{KUSDT_TILE\.id\}/, file);
    assert.ok(!/Tether|\bdate\b/i.test(KUSDT_TILE.title + KUSDT_TILE.sub), "no issuer or date claims");
    assert.ok(!text.includes("Trestly"), file + " names no bridge provider");
  }
  for (const file of ["components/kasgate-pay-sandbox.tsx", "components/stablecoin-settlement-panel.tsx"]) {
    const text = src(file);
    assert.match(text.slice(0, text.indexOf("data-rail={KUSDT_TILE.id}")), /COMING_SOON|isComingSoonRail/, file + " comes after coming-soon rails");
    assert.match(text.slice(Math.max(0, text.indexOf("data-rail={KUSDT_TILE.id}") - 300), text.indexOf("data-rail={KUSDT_TILE.id}") + 600), /disabled=\{KUSDT_TILE\.disabled\}/, file);
  }
  const tn = kasgatePayAutoJs("kaspa:testnet-10");
  const mn = kasgatePayAutoJs("kaspa:mainnet");
  assert.ok(tn.includes('"Testnet 10 experimental"'));
  assert.ok(mn.includes('"Coming soon on Mainnet"'));
  assert.ok(!tn.includes("Trestly") && !mn.includes("Trestly"));
});
