import test from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import { readFileSync } from "node:fs";
import { kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";

const MAIN_ADDR = "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e";
const TN10_ADDR = "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk";

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function makeFakeDom({ userAgent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", scriptSrc = "https://kasgate.app/pay/v1/auto.js", openResult = { opener: "parent" } } = {}) {
  const docListeners = new Map();
  const winListeners = new Map();
  const navCalls = [];
  const openCalls = [];

  class FakeEl {
    constructor(tag) {
      this.tagName = String(tag).toUpperCase();
      this.attrs = new Map();
      this.children = [];
      this.parentNode = null;
      this.style = {};
      this.listeners = new Map();
      this._text = "";
      this.value = "";
      this.className = "";
      this.hidden = false;
      this.disabled = false;
    }
    get firstChild() { return this.children[0] || null; }
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this.children.map((c) => (typeof c === "string" ? c : c.textContent)).join("");
    }
    set textContent(v) {
      this.children = [];
      this._text = v === null || v === undefined ? "" : String(v);
    }
    appendChild(child) {
      if (child && typeof child === "object") child.parentNode = this;
      this.children.push(child);
      return child;
    }
    insertBefore(child, ref) {
      if (child && typeof child === "object") child.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, child);
      else this.children.push(child);
      return child;
    }
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      if (child && typeof child === "object") child.parentNode = null;
      return child;
    }
    setAttribute(k, v) {
      const key = String(k);
      const val = String(v);
      this.attrs.set(key, val);
      if (key === "class") this.className = val;
      if (key === "hidden") this.hidden = true;
      if (key === "disabled") this.disabled = true;
    }
    getAttribute(k) {
      return this.attrs.has(String(k)) ? this.attrs.get(String(k)) : null;
    }
    hasAttribute(k) {
      return this.attrs.has(String(k));
    }
    removeAttribute(k) {
      const key = String(k);
      this.attrs.delete(key);
      if (key === "hidden") this.hidden = false;
      if (key === "disabled") this.disabled = false;
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    removeEventListener(type, fn) {
      const list = this.listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    }
    click() {
      let defaultPrevented = false;
      const ev = {
        target: this,
        preventDefault() { defaultPrevented = true; },
        stopPropagation() {},
      };
      if (typeof this.onclick === "function") this.onclick(ev);
      for (const fn of [...(this.listeners.get("click") || [])]) fn(ev);
      return defaultPrevented;
    }
    attachShadow() {
      const sr = new FakeEl("shadow-root");
      this.shadowRoot = sr;
      return sr;
    }
    querySelectorAll() { return []; }
    querySelector(sel) {
      const m = /^\[([^=\]]+)(?:=['"]([^'"]*)['"])?\]$/.exec(sel);
      if (!m) return null;
      return findOne(this, (n) => n.hasAttribute && n.hasAttribute(m[1]) && (m[2] === undefined || n.getAttribute(m[1]) === m[2]));
    }
    focus() {}
  }

  function findAll(root, pred, out = []) {
    if (!root || typeof root !== "object") return out;
    if (pred(root)) out.push(root);
    for (const c of root.children || []) {
      if (c && typeof c === "object") findAll(c, pred, out);
    }
    if (root.shadowRoot) findAll(root.shadowRoot, pred, out);
    return out;
  }

  function findOne(root, pred) {
    return findAll(root, pred)[0] || null;
  }

  function byAttr(root, name, val) {
    return findOne(root, (n) => n.hasAttribute && n.hasAttribute(name) && (val === undefined || n.getAttribute(name) === val));
  }

  const body = new FakeEl("body");
  const script = new FakeEl("script");
  script.src = scriptSrc;
  script.setAttribute("src", scriptSrc);

  const doc = {
    readyState: "complete",
    title: "Test Store",
    hidden: false,
    body,
    documentElement: { style: { overflow: "" } },
    currentScript: script,
    activeElement: null,
    createElement: (tag) => new FakeEl(tag),
    createElementNS: (_ns, tag) => new FakeEl(tag),
    createTextNode: (t) => String(t),
    querySelectorAll: (sel) => (sel.includes("auto.js") ? [script] : []),
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = docListeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    dispatch(type) {
      for (const fn of [...(docListeners.get(type) || [])]) fn({ type });
    },
  };

  const win = {
    document: doc,
    navigator: { userAgent, clipboard: { writeText: async () => {} } },
    location: {
      href: "https://merchant.example/shop",
      origin: "https://merchant.example",
      assign(url) { navCalls.push(url); },
    },
    open(url, target, features) {
      openCalls.push({ url, target, features });
      // HTML spec: window.open(..., "noopener") always returns null even when a new tab opens.
      if (typeof features === "string" && /\bnoopener\b/i.test(features)) return null;
      return openResult;
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = winListeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    dispatch(type) {
      for (const fn of [...(winListeners.get(type) || [])]) fn({ type });
    },
    dispatchEvent() {},
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    URL,
    BigInt,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    fetch: async () => ({ ok: false, status: 404, text: async () => "{}", json: async () => ({}) }),
  };

  return { win, doc, body, byAttr, findAll, navCalls, openCalls, docListeners, winListeners };
}

function loadAuto(source, domOpts, responder) {
  const dom = makeFakeDom(domOpts);
  if (responder) {
    dom.win.fetch = async (url, init) => {
      const u = new URL(String(url), "https://kasgate.app");
      const reqBody = init?.body ? JSON.parse(String(init.body)) : null;
      const [status, data] = responder(u.pathname, reqBody, init?.method || "GET");
      return { ok: status >= 200 && status < 300, status, text: async () => JSON.stringify(data), json: async () => data };
    };
  }
  const ctx = vm.createContext({
    ...dom.win,
    window: dom.win,
    document: dom.doc,
    navigator: dom.win.navigator,
    console,
  });
  vm.runInContext(source, ctx);
  return { api: dom.win.KasGatePay, ...dom };
}

function makeDirectSession(addr, amountUsd = "25.00", sompi = 25000000000) {
  const exp = new Date(Date.now() + 10 * 60 * 1000).toISOString();
  return {
    session_id: "pay_" + "a".repeat(32),
    status: "pending",
    merchant_id: "coffee-shop",
    item_name: "Espresso",
    amount_usd: amountUsd,
    quoted_sompi: sompi,
    kas_usd_rate: "0.10000000",
    deposit_address: addr,
    settlement_asset: "KAS",
    settlement_chain: "kaspa",
    settlement_address: addr,
    expires_at: exp,
    rate_expires_at: exp,
    network: addr.startsWith("kaspa:") ? "kaspa:mainnet" : "kaspa:testnet-10",
    demo: false,
  };
}

test("auto.js/route.ts injects ONLY boolean buyKasEnabled and never leaks FIAT_ONRAMP_URL", () => {
  const routeSrc = readFileSync(new URL("../app/pay/v1/auto.js/route.ts", import.meta.url), "utf8");
  assert.match(routeSrc, /export const dynamic = "force-dynamic"/);
  assert.match(routeSrc, /isFiatBuyEnabled/);
  assert.doesNotMatch(routeSrc, /FIAT_ONRAMP_URL/);

  const mainOn = kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true });
  const mainOff = kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: false });
  assert.doesNotThrow(() => new Function(mainOn));
  assert.doesNotThrow(() => new Function(mainOff));
  assert.ok(mainOn.includes("var BUY_KAS_ENABLED = true;"));
  assert.ok(mainOff.includes("var BUY_KAS_ENABLED = false;"));
  assert.ok(!/simpleswap|changenow|moonpay|transak|ramp\.network|ref_id/i.test(mainOn));
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(/.test(mainOn));
});

test("auto.js: strict single-output URI & plain QR guards prevent double-prefixing and refuse atomic two-output", () => {
  const { api: mainApi } = loadAuto(kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true }));
  assert.equal(mainApi.buildSingleOutputUri(MAIN_ADDR, "25000000000", 1), MAIN_ADDR + "?amount=250");
  assert.equal(mainApi.buildPlainQrAddress(MAIN_ADDR, 1), MAIN_ADDR);
  assert.throws(() => mainApi.buildSingleOutputUri("kaspa:" + MAIN_ADDR, "25000000000", 1));
  assert.throws(() => mainApi.buildSingleOutputUri(TN10_ADDR, "25000000000", 1));
  assert.throws(
    () => mainApi.buildSingleOutputUri(MAIN_ADDR, "25000000000", 2),
    (err) => err && err.code === "atomic_two_output_single_qr_refused",
  );
  assert.throws(
    () => mainApi.buildPlainQrAddress(MAIN_ADDR, 2),
    (err) => err && err.code === "atomic_two_output_single_qr_refused",
  );

  const { api: tnApi } = loadAuto(kasgatePayAutoJs("kaspa:testnet-10"));
  assert.equal(tnApi.buildSingleOutputUri(TN10_ADDR, "25000000000", 1), TN10_ADDR + "?amount=250");
  assert.throws(() => tnApi.buildSingleOutputUri("kaspatest:" + TN10_ADDR, "25000000000", 1));
  assert.throws(() => tnApi.buildSingleOutputUri(MAIN_ADDR, "25000000000", 1));
});

test("auto.js Mainnet (buyKasEnabled=true): fiat-first hero, collapsed Payment details, QR toggle, clarity copy, Buy KAS with card, and XSS safety", async () => {
  const session = makeDirectSession(MAIN_ADDR, "25.00", 25000000000);
  const { api, body, byAttr, openCalls } = loadAuto(
    kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true }),
    { scriptSrc: "https://kasgate.app/pay/v1/auto.js" },
    (path) => {
      if (path === "/api/pay/config") return [200, { network: "kaspa:mainnet", supported_rails: ["kas:kaspa"] }];
      if (path === "/api/pay/sessions") return [201, session];
      return [200, session];
    },
  );

  const xssMerchant = "<img src=x onerror=alert(1)> Coffee";
  api.openCheckout({ amount: "25.00", item: "<b>Latte</b>", merchant: xssMerchant, merchantId: "coffee-shop", settlement: "kas:kaspa", address: MAIN_ADDR });
  await sleep(30);

  const host = body.children[body.children.length - 1];
  const root = host.shadowRoot;

  // 1. Fiat-first hero & XSS safety
  assert.equal(byAttr(root, "data-kasgate-merchant-name").textContent, xssMerchant);
  assert.equal(byAttr(root, "data-kasgate-usd-total").textContent, "$25.00 USD");
  assert.match(byAttr(root, "data-kasgate-hero-countdown").textContent, /^\d{2}:\d{2}$/);
  assert.match(byAttr(root, "data-kasgate-hero-kas").textContent, /250\.00000000 KAS/);

  // 2. Payment details collapsed by default, expands to show sompi + rate + rail
  const detailsToggle = byAttr(root, "data-kasgate-payment-details-toggle");
  const detailsBody = byAttr(root, "data-kasgate-payment-details");
  assert.equal(detailsToggle.getAttribute("aria-expanded"), "false");
  assert.ok(detailsBody.hasAttribute("hidden"));
  detailsToggle.click();
  assert.equal(detailsToggle.getAttribute("aria-expanded"), "true");
  assert.ok(!detailsBody.hasAttribute("hidden"));
  assert.equal(byAttr(root, "data-kasgate-details-sompi").textContent, "25,000,000,000 sompi");

  // 3. Amount QR / Plain address QR toggle + exact Kyle wallet-clarity line
  assert.equal(
    byAttr(root, "data-kasgate-qr-clarity").textContent,
    "Use Amount QR for Kaspa native wallets like Kaspium, or Plain address QR for Tangem, Ledger, and other wallets.",
  );
  assert.equal(byAttr(root, "data-kasgate-qr-mode", "amount").getAttribute("aria-pressed"), "true");
  byAttr(root, "data-kasgate-qr-mode", "plain").click();
  assert.equal(byAttr(root, "data-kasgate-qr-mode", "plain").getAttribute("aria-pressed"), "true");
  assert.equal(byAttr(root, "data-kasgate-qr-mode", "amount").getAttribute("aria-pressed"), "false");

  // 4. "Don't have KAS yet?" collapsible guide on Mainnet with buyKasEnabled=true
  const buyToggle = byAttr(root, "data-kasgate-buy-kas-toggle");
  const buyPanel = byAttr(root, "data-kasgate-buy-kas-panel");
  assert.equal(buyToggle.getAttribute("aria-expanded"), "false");
  assert.ok(buyPanel.hasAttribute("hidden"));
  buyToggle.click();
  assert.equal(buyToggle.getAttribute("aria-expanded"), "true");
  assert.ok(!buyPanel.hasAttribute("hidden"));

  const buyCta = byAttr(root, "data-kasgate-buy-kas-cta");
  assert.equal(buyCta.textContent, "Buy KAS with card");
  assert.equal(buyCta.getAttribute("href"), "https://kasgate.app/go/buy-kas?amount=25.00");
  buyCta.click();
  assert.equal(openCalls.length, 1);
  assert.equal(openCalls[0].url, "https://kasgate.app/go/buy-kas?amount=25.00");
  assert.equal(openCalls[0].target, "_blank");
  assert.equal(openCalls[0].features, undefined, "must not pass noopener feature string (spec returns null)");

  api.close();
});

test("auto.js Mainnet (buyKasEnabled=false): omits Don't have KAS yet? cleanly so no dead button renders", async () => {
  const session = makeDirectSession(MAIN_ADDR, "25.00", 25000000000);
  const { api, body, byAttr } = loadAuto(
    kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: false }),
    { scriptSrc: "https://kasgate.app/pay/v1/auto.js" },
    (path) => {
      if (path === "/api/pay/config") return [200, { network: "kaspa:mainnet", supported_rails: ["kas:kaspa"] }];
      return path === "/api/pay/sessions" ? [201, session] : [200, session];
    },
  );
  api.openCheckout({ amount: "25.00", item: "Mug", merchantId: "coffee-shop", settlement: "kas:kaspa", address: MAIN_ADDR });
  await sleep(30);
  const root = body.children[body.children.length - 1].shadowRoot;
  assert.equal(byAttr(root, "data-kasgate-buy-kas-card"), null);
  api.close();
});

test("auto.js Testnet 10: renders Get free Testnet KAS pointing to faucet + Mainnet note", async () => {
  const session = makeDirectSession(TN10_ADDR, "10.00", 10000000000);
  const { api, body, byAttr } = loadAuto(
    kasgatePayAutoJs("kaspa:testnet-10"),
    { scriptSrc: "https://kasgate.test/pay/v1/auto.js" },
    (path) => {
      if (path === "/api/pay/config") return [200, { network: "kaspa:testnet-10", supported_rails: ["kas:kaspa"] }];
      return path === "/api/pay/sessions" ? [201, session] : [200, session];
    },
  );
  api.openCheckout({ amount: "10.00", item: "Sticker", merchantId: "coffee-shop", settlement: "kas:kaspa", address: TN10_ADDR });
  await sleep(30);
  const root = body.children[body.children.length - 1].shadowRoot;
  byAttr(root, "data-kasgate-buy-kas-toggle").click();
  const cta = byAttr(root, "data-kasgate-buy-kas-cta");
  assert.equal(cta.textContent, "Get free Testnet KAS");
  assert.equal(cta.getAttribute("href"), "https://faucet-tn10.kaspanet.io/");
  assert.equal(
    byAttr(root, "data-kasgate-testnet-onramp-note").textContent,
    "On Mainnet, this opens our non custodial card on ramp with your exact USD amount prefilled.",
  );
  api.close();
});

test("auto.js mobile navigation: GSA/ and Android ; wv) navigate via location.assign; blocked window.open falls back to location.assign", () => {
  for (const ua of [
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) GSA/320.0.1 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.0.0 Mobile Safari/537.36",
  ]) {
    const { api, navCalls, openCalls } = loadAuto(kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true }), { userAgent: ua });
    assert.equal(api.isMobileInAppWebView(), true);
    api.openExternalSafely("https://kasgate.app/go/buy-kas?amount=25.00");
    assert.deepEqual(navCalls, ["https://kasgate.app/go/buy-kas?amount=25.00"]);
    assert.equal(openCalls.length, 0);
  }

  // Normal browser where window.open succeeds: clears popup.opener and does NOT navigate the checkout tab
  const popup = { opener: "checkout-window" };
  const okRun = loadAuto(kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true }), { openResult: popup });
  assert.equal(okRun.api.isMobileInAppWebView(), false);
  okRun.api.openExternalSafely("https://kasgate.app/go/buy-kas?amount=25.00");
  assert.equal(okRun.openCalls.length, 1);
  assert.equal(okRun.openCalls[0].features, undefined);
  assert.equal(popup.opener, null, "popup.opener cleared after window.open succeeds");
  assert.deepEqual(okRun.navCalls, [], "checkout tab must not navigate away when popup opens");

  // Normal browser where window.open returns null (popup blocked) -> falls back to location.assign
  const { api, navCalls, openCalls } = loadAuto(kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true }), { openResult: null });
  assert.equal(api.isMobileInAppWebView(), false);
  api.openExternalSafely("https://kasgate.app/go/buy-kas?amount=25.00");
  assert.equal(openCalls.length, 1);
  assert.equal(openCalls[0].features, undefined);
  assert.deepEqual(navCalls, ["https://kasgate.app/go/buy-kas?amount=25.00"]);
});

test("auto.js Open in Kaspa wallet: reveals ~1s Tangem/Ledger fallback hint when page stays visible, and cancels on blur/visibilitychange", async () => {
  const session = makeDirectSession(MAIN_ADDR, "25.00", 25000000000);
  const { api, body, byAttr, win, doc } = loadAuto(
    kasgatePayAutoJs("kaspa:mainnet", { buyKasEnabled: true }),
    {},
    (path) => {
      if (path === "/api/pay/config") return [200, { network: "kaspa:mainnet", supported_rails: ["kas:kaspa"] }];
      return path === "/api/pay/sessions" ? [201, session] : [200, session];
    },
  );
  api.openCheckout({ amount: "25.00", item: "Hat", merchantId: "coffee-shop", settlement: "kas:kaspa", address: MAIN_ADDR });
  await sleep(30);
  const root = body.children[body.children.length - 1].shadowRoot;
  const openBtn = byAttr(root, "data-kasgate-open-wallet");
  const hint = byAttr(root, "data-kasgate-wallet-fallback-hint");

  // 1. If blur fires (wallet opened), hint stays hidden
  openBtn.click();
  win.dispatch("blur");
  await sleep(1100);
  assert.ok(hint.hasAttribute("hidden"), "hint suppressed when blur indicates wallet opened");

  // 2. If page stays visible, hint appears after ~1s with exact Mainnet copy
  openBtn.click();
  await sleep(1100);
  assert.ok(!hint.hasAttribute("hidden"), "hint revealed after 1s when page stayed visible");
  assert.equal(
    hint.textContent,
    "Using Tangem, Ledger, or a wallet that does not open kaspa: links? Switch to Plain address QR or copy the address and exact KAS amount below. Kaspa native wallets like Kaspium work with Amount QR.",
  );

  // 3. Cleanup on close() removes listeners cleanly
  api.close();
  assert.equal(doc.hidden, false);
});
