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
  checkCreateSessionRequest,
  getRail,
  isComingSoonRail,
  railLaunchStatus,
} from "./kasgate-pay.ts";
import { COMING_SOON_CHECKOUT_RAILS, SELECTABLE_CHECKOUT_RAILS } from "./kasgate-pay-stablecoin.ts";
import { KASGATE_PAY_AUTO_JS } from "./kasgate-pay-auto-js.ts";

const COMING_SOON = ["usdc:solana", "usdt:bnb", "usdt:base", "usdt:solana"];
const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("launch rails: only Direct KAS and USDC on Base are live; the other four are coming soon; Tron stays retired", () => {
  assert.deepEqual([...LIVE_SETTLEMENT_RAIL_IDS], ["kas:kaspa", "usdc:base"]);
  assert.deepEqual([...COMING_SOON_RAIL_IDS], COMING_SOON);
  assert.deepEqual(RAIL_PICKER_RAILS.map((r) => r.id), ["kas:kaspa", "usdc:base", ...COMING_SOON]);
  assert.deepEqual(RAIL_PICKER_RAILS.map((r) => railLaunchStatus(r.id)), ["live", "live", "coming_soon", "coming_soon", "coming_soon", "coming_soon"]);
  for (const id of COMING_SOON) assert.equal(isComingSoonRail(id), true, id);
  assert.equal(railLaunchStatus("usdt:trc20"), "retired");
  assert.ok(!RAIL_PICKER_RAILS.some((r) => r.id === "usdt:trc20"));
  assert.equal(OFFERED_SETTLEMENT_RAILS.length, 6);
  assert.match(MAINNET_BETA_RAILS_TEXT, /^Direct KAS and USDC on Base live for Mainnet Beta, with USDC on Solana and USDT on BNB, Base, and Solana coming soon\.$/);
});

test("dashboard: selectable checkout rails are Direct KAS and USDC on Base; four coming-soon rails are display-only", () => {
  assert.deepEqual(SELECTABLE_CHECKOUT_RAILS.map((r) => r.id), ["direct:kas", "base:usdc"]);
  assert.deepEqual(COMING_SOON_CHECKOUT_RAILS.map((r) => r.label), ["USDC on Solana", "USDT on BNB Smart Chain", "USDT on Base", "USDT on Solana"]);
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
  assert.match(src("app/docs/page.tsx"), /Direct KAS and USDC on Base live for Mainnet Beta/);
  assert.ok(!src("app/docs/page.tsx").includes("six settlement rails"));
});

test("pay sessions: the four coming-soon rails are refused with unsupported_rail; live rails still pass", () => {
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
const SOON_IDS = ["solana:usdc", "bnb:usdt", "base:usdt", "solana:usdt"];

test("auto.js checkout: Direct KAS and USDC on Base selectable; four coming-soon rails shown disabled and not selectable", async () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  const group = findAll(root, (n) => n.hasAttribute("data-kasgate-rail-selector"))[0];
  const buttons = findAll(group, (n) => n.hasAttribute("data-kasgate-rail"));
  assert.deepEqual(buttons.map((b) => b.getAttribute("data-kasgate-rail")), ["direct:kas", "base:usdc", ...SOON_IDS]);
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
    assert.match(text, /is coming soon\. This merchant must use Direct KAS or USDC on Base\./, id);
    assert.equal(calls.filter((c) => c.path === "/api/pay/sessions").length, 0, id + " must not open a session");
    api.close();
  }
  const ok = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  ok.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  assert.equal(findAll(sheetOf(ok.body), (n) => /is coming soon\. This merchant/.test(n._text || "")).length, 0);
  ok.api.close();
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
  for (const s of ["GateKeeper / 402", "LIVE", "BETA", "COMING SOON", "Try demo →", "View specs →", "1.5% (coming soon)"]) assert.ok(home.includes(s), s);
  assert.ok(home.includes("0.2 KAS minimum fee output · 0.41 KAS min vault close · L1 network fees passed through at cost · Stablecoin swap spreads itemized separately."));
  const how = src("components/how-it-works-switcher.tsx");
  assert.ok(how.includes('label: "Direct L1"') && how.includes('label: "Micro-Call Vault"'));
  const nav = src("lib/site-nav.ts");
  for (const s of ["GateKeeper", "KasGate Pay", "Quickstart", "Docs", "Directory", "Beta Guide", "Dashboard"]) assert.ok(nav.includes('"' + s + '"'), s);
  assert.ok(src("components/site-chrome.tsx").includes("Get Started"));
  const dash = src("components/dashboard-client.tsx");
  assert.ok(dash.includes("data-dashboard-nav") && dash.includes("lg:flex-col"));
});
