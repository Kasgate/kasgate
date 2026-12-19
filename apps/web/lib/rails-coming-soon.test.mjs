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
import { KASGATE_PAY_AUTO_JS } from "./kasgate-pay-auto-js.ts";

const COMING_SOON = ["usdt:base"];
const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("launch rails: only Direct KAS and USDC on Base are live; the three USDT rails are coming soon; Tron and USDC on Solana are removed", () => {
  assert.deepEqual([...LIVE_SETTLEMENT_RAIL_IDS], ["kas:kaspa", "usdc:base", "usdt:bnb", "usdt:solana"]);
  assert.deepEqual([...COMING_SOON_RAIL_IDS], COMING_SOON);
  assert.deepEqual(RAIL_PICKER_RAILS.map((r) => r.id), ["kas:kaspa", "usdc:base", "usdt:bnb", "usdt:solana", ...COMING_SOON]);
  assert.deepEqual(RAIL_PICKER_RAILS.map((r) => railLaunchStatus(r.id)), ["live", "live", "live", "live", "coming_soon"]);
  for (const id of COMING_SOON) assert.equal(isComingSoonRail(id), true, id);
  assert.equal(railLaunchStatus("usdt:trc20"), "retired");
  assert.equal(railLaunchStatus("usdc:solana"), "retired");
  assert.ok(!RAIL_PICKER_RAILS.some((r) => r.id === "usdt:trc20" || r.id === "usdc:solana"));
  assert.ok(!OFFERED_SETTLEMENT_RAILS.some((r) => r.id === "usdc:solana"));
  assert.equal(OFFERED_SETTLEMENT_RAILS.length, 5);
  // USDC on Base is the only USDC option.
  assert.deepEqual(RAIL_PICKER_RAILS.filter((r) => r.id.startsWith("usdc:")).map((r) => r.id), ["usdc:base"]);
  assert.match(MAINNET_BETA_RAILS_TEXT, /^Direct KAS, USDC on Base, USDT on BNB, and USDT on Solana live for Mainnet Beta, with USDT on Base coming soon\.$/);
});

test("dashboard: selectable checkout rails are Direct KAS and USDC on Base; three coming-soon USDT rails are display-only", () => {
  assert.deepEqual(SELECTABLE_CHECKOUT_RAILS.map((r) => r.id), ["direct:kas", "base:usdc", "bnb:usdt", "solana:usdt"]);
  assert.deepEqual(COMING_SOON_CHECKOUT_RAILS.map((r) => r.label), ["USDT on Base"]);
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
  assert.match(docs, /MAINNET_BETA_RAILS_TEXT/);
  assert.match(src("app/docs/page.tsx"), /Direct KAS, USDC on Base, USDT on BNB, and USDT on Solana live for Mainnet Beta/);
  assert.ok(!src("app/docs/page.tsx").includes("six settlement rails"));
});

test("pay sessions: the three coming-soon rails are refused with unsupported_rail; live rails still pass", () => {
  const base = { merchant_id: "demo-store", amount_usd: "29.00", demo: true };
  for (const id of COMING_SOON) {
    const [asset, chain] = id.split(":");
    const r = checkCreateSessionRequest({ ...base, settlement_asset: asset.toUpperCase(), settlement_chain: chain, settlement_address: getRail(id).sampleAddress });
    assert.equal(r.ok, false, id);
    assert.equal(r.code, "unsupported_rail", id);
    assert.match(r.error, /coming soon/);
    const v = checkCreateSessionRequest({ ...base, settlement_asset: " " + asset, settlement_chain: chain.toUpperCase() + " ", settlement_address: getRail(id).sampleAddress });
    assert.equal(v.ok, false, id + " variant");
    assert.equal(v.code, "unsupported_rail");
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
const SOON_IDS = ["base:usdt"];

test("auto.js checkout: Direct KAS and USDC on Base selectable; three coming-soon rails shown disabled and not selectable", async () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  const group = findAll(root, (n) => n.hasAttribute("data-kasgate-rail-selector"))[0];
  const buttons = findAll(group, (n) => n.hasAttribute("data-kasgate-rail"));
  assert.deepEqual(buttons.map((b) => b.getAttribute("data-kasgate-rail")), ["direct:kas", "base:usdc", "bnb:usdt", "solana:usdt", ...SOON_IDS, "kusdt:kaspa"]);
  for (const id of ["direct:kas", "base:usdc"]) {
    const b = railBtn(root, id);
    assert.equal(b.hasAttribute("disabled"), false, id);
    assert.notEqual(b.getAttribute("data-kasgate-rail-status"), "coming_soon");
  }
  for (const id of SOON_IDS) {
    const b = railBtn(root, id);
    assert.equal(b.hasAttribute("disabled"), true, id);
    assert.equal(b.getAttribute("aria-disabled"), "true", id);
    assert.equal(b.getAttribute("data-kasgate-rail-status"), "coming_soon", id);
    assert.match(b.textContent, /Coming soon/, id);
    b.click();
    await sleep(5);
    assert.equal(b.getAttribute("aria-checked"), "false", id);
    assert.equal(railBtn(root, "direct:kas").getAttribute("aria-checked"), "true", id + " click must not change the rail");
  }
  assert.equal(railBtn(root, "tron:usdt"), undefined);
  railBtn(root, "base:usdc").click();
  await sleep(10);
  assert.equal(railBtn(root, "base:usdc").getAttribute("aria-checked"), "true");
  for (const id of SOON_IDS) assert.equal(railBtn(root, id).hasAttribute("disabled"), true, id + " stays disabled after switching");
  api.close();
});

test("auto.js checkout: a merchant embed naming a coming-soon settlement rail is refused, never swapped for another rail", async () => {
  for (const id of COMING_SOON) {
    const { api, body, calls } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]), {
      "data-settlement": id,
      "data-address": getRail(id).sampleAddress,
    });
    api.openCheckout({ amount: "49.99", item: "Hoodie" });
    await sleep(30);
    const status = findAll(sheetOf(body), (n) => n.hasAttribute("data-kasgate-status"))[0];
    const text = status ? status.textContent : findAll(sheetOf(body), (n) => /coming soon\./.test(n._text || "")).map((n) => n._text).join(" |");
    assert.match(text, /is coming soon\. This merchant must use Direct KAS, USDC on Base, USDT on BNB, or USDT on Solana\./, id);
    assert.equal(calls.filter((c) => c.path === "/api/pay/sessions").length, 0, id + " must not open a session");
    api.close();
  }
  const ok = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  ok.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  assert.equal(findAll(sheetOf(ok.body), (n) => /is coming soon\. This merchant/.test(n._text || "")).length, 0);
  ok.api.close();
});

test("auto.js checkout: coming-soon rails are recognised in any case or with surrounding whitespace", async () => {
  for (const id of COMING_SOON) {
    for (const variant of [id.toUpperCase(), "  " + id + " ", " " + id.toUpperCase() + "\t"]) {
      const { api, body, calls } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]), {
        "data-settlement": variant,
        "data-address": getRail(id).sampleAddress,
      });
      api.openCheckout({ amount: "49.99", item: "Hoodie" });
      await sleep(30);
      const status = findAll(sheetOf(body), (n) => n.hasAttribute("data-kasgate-status"))[0];
      const text = status ? status.textContent : findAll(sheetOf(body), (n) => /coming soon\./.test(n._text || "")).map((n) => n._text).join(" |");
      assert.match(text, /is coming soon\. This merchant must use Direct KAS, USDC on Base, USDT on BNB, or USDT on Solana\./, JSON.stringify(variant));
      assert.equal(calls.filter((c) => c.path === "/api/pay/sessions").length, 0, JSON.stringify(variant));
      api.close();
    }
    const { api, body, calls } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
    api.openCheckout({ amount: "49.99", item: "Hoodie", settlement: " " + id.toUpperCase() + " ", address: getRail(id).sampleAddress });
    await sleep(30);
    const status = findAll(sheetOf(body), (n) => n.hasAttribute("data-kasgate-status"))[0];
    const text = status ? status.textContent : findAll(sheetOf(body), (n) => /coming soon\./.test(n._text || "")).map((n) => n._text).join(" |");
    assert.match(text, /is coming soon\./, "openCheckout " + id);
    assert.equal(calls.filter((c) => c.path === "/api/pay/sessions").length, 0, "openCheckout " + id);
    api.close();
  }
});

// ---------------------------------------------------------------- homepage layout + dashboard settlement labels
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
  assert.ok(home.includes("Try it now — no wallet →") && home.includes("Monetize an API"));
  assert.ok(home.includes("min-h-[44px] w-full") && home.includes("sm:w-auto"));
  for (const s of ["GateKeeper / 402", "LIVE", "BETA", "COMING SOON", "Try demo →", "View specs →", "1.5% <span", "(coming soon)</span>"]) assert.ok(home.includes(s), s);
  assert.ok(home.includes("0.2 KAS min fee output · 0.41 KAS min vault close · L1 network fees at cost · Stablecoin swap spreads itemized separately."));
  assert.ok(home.includes("Non-Custodial Payments &amp; Pay-Per-Call APIs for Kaspa") && home.includes("Instant Payment Rails on Kaspa"));
  assert.ok(!home.includes("1:1 stablecoin settlement on Kaspa L1"), "Pay card must not claim L1 stablecoin settlement");
  const how = src("components/how-it-works-switcher.tsx");
  assert.ok(how.includes('label: "Direct L1 Call"') && how.includes('label: "Micro-Call Vault"'));
  for (const s of ["1. API Call Initiated", "2. Immediate L1 Settlement", "3. Data Delivered", "1. Vault Funded Once", "2. Off-Chain Metering", "3. Batched L1 Settlement"]) assert.ok(how.includes(s), s);
  const chrome = src("components/site-chrome.tsx");
  assert.ok(chrome.includes('"testnet beta · Kaspa testnet-10"') && chrome.includes('"mainnet beta · Kaspa mainnet"'));
  assert.ok(chrome.includes('Kas<span className="text-[#49eacb]">Gate</span>'), "logo wordmark colour unchanged");
  const nav = src("lib/site-nav.ts");
  for (const s of ["GateKeeper", "KasGate Pay", "Quickstart", "Agent Quickstart", "OpenAPI spec", "Docs", "Directory", "Beta Guide", "Dashboard"]) assert.ok(nav.includes('"' + s + '"'), s);
  assert.ok(src("components/site-chrome.tsx").includes("Get Started"));
  const dash = src("components/dashboard-client.tsx");
  assert.ok(dash.includes("data-dashboard-nav") && dash.includes("lg:flex-col"));
});

test("auto.js checkout: the kUSDT tile is disabled, and an embed naming kUSDT is refused, never swapped", async () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const k = railBtn(sheetOf(body), "kusdt:kaspa");
  assert.ok(k, "kUSDT tile rendered");
  assert.equal(k.hasAttribute("disabled"), true);
  assert.equal(k.getAttribute("aria-disabled"), "true");
  assert.equal(k.getAttribute("data-kasgate-rail-status"), "coming_soon");
  assert.ok(k.textContent.includes("kUSDT on Kaspa L1 \u00b7 Coming soon (experimental)"), k.textContent);
  assert.ok(k.textContent.includes("Bridged USDT on Kaspa via Trestly. Under evaluation and not yet selectable."));
  api.close();
  for (const settlement of ["kusdt:kaspa", " KASPA:KUSDT", "KUSDT"]) {
    const t = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]), { "data-settlement": settlement });
    t.api.openCheckout({ amount: "49.99", item: "Hoodie" });
    await sleep(30);
    const status = findAll(sheetOf(t.body), (n) => n.hasAttribute("data-kasgate-status"))[0];
    const text = status ? status.textContent : findAll(sheetOf(t.body), (n) => /coming soon\./.test(n._text || "")).map((n) => n._text).join(" |");
    assert.match(text, /kUSDT on Kaspa L1 is coming soon\. This merchant must use Direct KAS, USDC on Base, USDT on BNB, or USDT on Solana\./, settlement);
    assert.equal(t.calls.filter((c) => c.path === "/api/pay/sessions").length, 0, settlement);
    t.api.close();
  }
});

// ---------------------------------------------------------------- kUSDT on Kaspa L1 (experimental, coming soon)
const KUSDT_VARIANTS = [
  ["KUSDT", "kaspa"],
  ["kusdt", "KASPA"],
  [" kaspa ", "kusdt"],
  ["KASPA", " KUSDT "],
  ["kusdt", "kaspa"],
  ["KUSDT", "kaspa "],
];

test("kUSDT: new checkout sessions naming kUSDT are refused as coming soon (422 unsupported_rail)", () => {
  const base = { merchant_id: "demo-store", amount_usd: "29.00", demo: true, settlement_address: getRail("kas:kaspa").sampleAddress };
  for (const [settlement_asset, settlement_chain] of KUSDT_VARIANTS) {
    const r = checkCreateSessionRequest({ ...base, settlement_asset, settlement_chain });
    assert.equal(r.ok, false, settlement_asset + ":" + settlement_chain);
    assert.equal(r.code, "unsupported_rail");
    assert.match(r.error, /kusdt:kaspa \(kUSDT on Kaspa L1\) is coming soon; use kas:kaspa \(Direct KAS\), usdc:base, usdt:bnb, or usdt:solana\./);
  }
  for (const id of ["kusdt:kaspa", " KASPA:KUSDT", "kusdt "]) assert.equal(isKusdtIdentifier(id), true, id);
  assert.equal(isKusdtIdentifier("usdt:kaspa"), false);
  const live = checkCreateSessionRequest({ ...base, settlement_asset: "USDC", settlement_chain: "base", settlement_address: getRail("usdc:base").sampleAddress });
  assert.equal(live.ok, true);
});

test("kUSDT: disabled experimental tile is rendered after the coming-soon USDT rails everywhere", () => {
  assert.equal(KUSDT_TILE.title, "kUSDT on Kaspa L1 \u00b7 Coming soon (experimental)");
  assert.equal(KUSDT_TILE.sub, "Bridged USDT on Kaspa via Trestly. Under evaluation and not yet selectable.");
  for (const file of ["components/kasgate-pay-sandbox.tsx", "components/stablecoin-settlement-panel.tsx", "app/docs/pay/page.tsx"]) {
    const text = src(file);
    assert.match(text, /KUSDT_TILE/, file);
    assert.match(text, /data-rail(-row)?=\{KUSDT_TILE\.id\}/, file);
    assert.ok(!/audit|Tether|\bdate\b/i.test(KUSDT_TILE.title + KUSDT_TILE.sub), "no audit, issuer or date claims");
  }
  for (const file of ["components/kasgate-pay-sandbox.tsx", "components/stablecoin-settlement-panel.tsx"]) {
    const text = src(file);
    const tile = text.slice(text.indexOf("data-rail={KUSDT_TILE.id}"));
    assert.match(text.slice(0, text.indexOf("data-rail={KUSDT_TILE.id}")), /COMING_SOON|isComingSoonRail/, file + " comes after coming-soon rails");
    assert.match(tile.slice(0, 400), /disabled/, file);
  }
  const auto = KASGATE_PAY_AUTO_JS;
  assert.ok(auto.includes("kUSDT on Kaspa L1 \\u00b7 Coming soon (experimental)") || auto.includes("kUSDT on Kaspa L1 \u00b7 Coming soon (experimental)"));
  assert.ok(auto.includes("Bridged USDT on Kaspa via Trestly. Under evaluation and not yet selectable."));
});
