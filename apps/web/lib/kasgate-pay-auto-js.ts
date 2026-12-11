/**
 * Source of https://kasgate.dagvault.io/pay/v1/auto.js (served by app/pay/v1/auto.js/route.ts).
 * Zero-dependency vanilla JS. Every string from the page, the merchant or the API is rendered with textContent;
 * the script never builds HTML from strings. Kaspa testnet-10 only.
 */
export const KASGATE_PAY_AUTO_JS: string = String.raw`(function () {
  "use strict";
  if (typeof window === "undefined" || typeof document === "undefined") return;
  if (window.KasGatePay && window.KasGatePay.__kasgatePay === true) {
    try { window.KasGatePay.scan(); } catch (e) { /* ignore */ }
    return;
  }

  var VERSION = "1.0.0";
  var NETWORK = "kaspa:testnet-10";
  var SCHEME = "kasgate-receipt-v1";
  var RECEIPT_EVENT = "kasgate-pay:receipt";
  var DEMO_RECEIPT_EVENT = "kasgate-pay:demo-receipt";
  var DEMO_KAS_USD_RATE = "0.10000000";
  var SANDBOX_REF_TAG = "kasgate-pay-sandbox-v1";
  var SESSION_RE = /^pay_[0-9a-f]{32}$/;
  var DEMO_DEPOSIT_ADDRESS = "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk";
  var MAX_CENTS = 1000000;
  var PRICE_SELECTORS = ["[data-kasgate-price]", "[itemprop=\"price\"]", ".kasgate-price"];
  var BOUND_ATTR = "data-kasgate-pay-bound";
  var RAILS = {
    "usdc:base": { label: "USDC on Base", badge: "1:1 USD \u2192 USDC on Base", format: "evm", direct: false },
    "usdc:solana": { label: "USDC on Solana", badge: "1:1 USD \u2192 USDC on Solana", format: "solana", direct: false },
    "usdt:bnb": { label: "USDT on BNB Smart Chain", badge: "1:1 USD \u2192 USDT on BNB Chain", format: "evm", direct: false },
    "usdt:trc20": { label: "USDT on TRON (TRC-20)", badge: "1:1 USD \u2192 USDT on TRC-20", format: "tron", direct: false },
    "usdt:base": { label: "USDT on Base", badge: "1:1 USD \u2192 USDT on Base", format: "evm", direct: false },
    "usdt:solana": { label: "USDT on Solana", badge: "1:1 USD \u2192 USDT on Solana", format: "solana", direct: false },
    "kas:kaspa": { label: "Direct KAS (testnet-10)", badge: "Direct KAS", format: "kaspatest", direct: true }
  };
  var STEPS = ["Pay KAS on L1", "L1 Verified", "1:1 USD Payout Routed", "kasgate-receipt-v1 Issued"];

  // ---- helpers ------------------------------------------------------------------------------------------------
  function hasOwn(obj, key) { return Object.prototype.hasOwnProperty.call(obj, key); }
  function isRail(id) { return typeof id === "string" && hasOwn(RAILS, id); }
  function clip(value, max) {
    var s = typeof value === "string" ? value : "";
    s = s.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim();
    return s.length > max ? s.slice(0, max - 1) + "\u2026" : s;
  }

  function parsePrice(input) {
    var text;
    if (typeof input === "number") {
      if (!isFinite(input) || input <= 0) return null;
      text = String(input);
    } else if (typeof input === "string") {
      text = input;
    } else {
      return null;
    }
    text = text.replace(/\u00a0/g, " ").trim();
    if (text === "" || text.length > 32) return null;
    text = text.replace(/^(?:US\$|USD\s*\$?|\$)\s*/i, "").replace(/\s*(?:USD|US\$)$/i, "");
    if (/^\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?$/.test(text)) text = text.replace(/,/g, "");
    var m = /^(0|[1-9]\d{0,4})(?:\.(\d{1,2}))?$/.exec(text);
    if (!m) return null;
    var whole = Number(m[1]);
    var frac = (m[2] || "");
    while (frac.length < 2) frac += "0";
    var cents = whole * 100 + Number(frac);
    if (cents < 1 || cents > MAX_CENTS) return null;
    return { cents: cents, amount: String(whole) + "." + frac };
  }

  /**
   * Visible price text: only a clean, standalone USD amount ("$29.00", "$1,299.00", "USD 29.00", "29.00 USD").
   * Anything else is rejected: other currency symbols, ranges, "From $X", exponents, or extra words around it.
   */
  function parsePriceText(text) {
    if (typeof text !== "string") return null;
    var t = text.replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
    if (t === "" || t.length > 32) return null;
    if (/[\u00a2-\u00a5\u0192\u058f\u060b\u09f2\u09f3\u0e3f\u17db\u20a0-\u20cf\ufdfc\ufe69\uff04\uffe0\uffe1\uffe5\uffe6]/.test(t)) return null;
    if (!/^(?:US\$|USD ?\$?|\$)? ?[0-9][0-9,]*(?:\.[0-9]{1,2})?(?: ?(?:USD|US\$))?$/i.test(t)) return null;
    return parsePrice(t);
  }

  /**
   * Price of a bound element. With both an explicit attribute (data-kasgate-price or itemprop content) and visible
   * text that parses as USD, the two must agree to the cent, or the element is refused.
   */
  function checkPrice(attrValue, visibleText) {
    var text = typeof visibleText === "string" ? visibleText.replace(/\u00a0/g, " ").trim() : "";
    if (typeof attrValue !== "string" || attrValue === "") return parsePriceText(text);
    var fromAttr = parsePrice(attrValue);
    if (!fromAttr) return null;
    var fromText = text ? parsePriceText(text) : null;
    if (fromText && Math.abs(fromText.cents - fromAttr.cents) > 0.5) return null;
    return fromAttr;
  }

  var B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
  function b58Len(s) {
    if (!/^[1-9A-HJ-NP-Za-km-z]+$/.test(s) || typeof BigInt !== "function") return -1;
    var n = BigInt(0), i, len = 0;
    for (i = 0; i < s.length; i++) n = n * BigInt(58) + BigInt(B58.indexOf(s.charAt(i)));
    while (n > BigInt(0)) { len++; n = n / BigInt(256); }
    for (i = 0; i < s.length && s.charAt(i) === "1"; i++) len++;
    return len;
  }
  var KCH = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
  function kaspaChecksumOk(data) {
    if (typeof BigInt !== "function") return true;
    var gens = [BigInt("0x98f2bc8e61"), BigInt("0x79b76d99e2"), BigInt("0xf33e5fb3c4"), BigInt("0xae2eabe2a8"), BigInt("0x1e4f43e470")];
    var mask = BigInt("0x07ffffffff");
    var values = [];
    var prefix = "kaspatest", i, j;
    for (i = 0; i < prefix.length; i++) values.push(prefix.charCodeAt(i) & 31);
    values.push(0);
    for (i = 0; i < data.length; i++) values.push(KCH.indexOf(data.charAt(i)));
    var c = BigInt(1);
    for (i = 0; i < values.length; i++) {
      var c0 = c >> BigInt(35);
      c = ((c & mask) << BigInt(5)) ^ BigInt(values[i]);
      for (j = 0; j < 5; j++) if ((c0 >> BigInt(j)) & BigInt(1)) c ^= gens[j];
    }
    return (c ^ BigInt(1)) === BigInt(0);
  }
  /** Format check only (the server re-validates, including EIP-55 and TRON checksums). */
  function validateAddress(railId, address) {
    if (!isRail(railId) || typeof address !== "string") return false;
    var a = address.trim();
    var f = RAILS[railId].format;
    if (f === "evm") return /^0x[0-9a-fA-F]{40}$/.test(a);
    if (f === "solana") return a.length >= 32 && a.length <= 44 && b58Len(a) === 32;
    if (f === "tron") return /^T[1-9A-HJ-NP-Za-km-z]{33}$/.test(a) && b58Len(a) === 25;
    var m = /^kaspatest:([qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61}|[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{63})$/.exec(a);
    return !!m && kaspaChecksumOk(m[1]);
  }

  function randomHex(bytes) {
    var arr = new Uint8Array(bytes);
    if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(arr);
    else for (var i = 0; i < bytes; i++) arr[i] = Math.floor(Math.random() * 256);
    var out = "";
    for (var k = 0; k < arr.length; k++) out += (arr[k] < 16 ? "0" : "") + arr[k].toString(16);
    return out;
  }

  /** SHA-256 of a UTF-8 string, lowercase hex (used for the demo receipt's request/response hashes). */
  function sha256Hex(text) {
    var K = [0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
      0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
      0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
      0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
      0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
      0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2];
    var bytes = [], i, j;
    var s = unescape(encodeURIComponent(String(text)));
    for (i = 0; i < s.length; i++) bytes.push(s.charCodeAt(i) & 255);
    var bitLen = bytes.length * 8;
    bytes.push(0x80);
    while (bytes.length % 64 !== 56) bytes.push(0);
    var hi = Math.floor(bitLen / 0x100000000), lo = bitLen >>> 0;
    bytes.push((hi >>> 24) & 255, (hi >>> 16) & 255, (hi >>> 8) & 255, hi & 255, (lo >>> 24) & 255, (lo >>> 16) & 255, (lo >>> 8) & 255, lo & 255);
    var H = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    var w = new Array(64);
    function rotr(x, n) { return (x >>> n) | (x << (32 - n)); }
    for (i = 0; i < bytes.length; i += 64) {
      for (j = 0; j < 16; j++) w[j] = (bytes[i + 4 * j] << 24) | (bytes[i + 4 * j + 1] << 16) | (bytes[i + 4 * j + 2] << 8) | bytes[i + 4 * j + 3];
      for (j = 16; j < 64; j++) {
        var s0 = rotr(w[j - 15], 7) ^ rotr(w[j - 15], 18) ^ (w[j - 15] >>> 3);
        var s1 = rotr(w[j - 2], 17) ^ rotr(w[j - 2], 19) ^ (w[j - 2] >>> 10);
        w[j] = (w[j - 16] + s0 + w[j - 7] + s1) | 0;
      }
      var a = H[0], b = H[1], c = H[2], d = H[3], e = H[4], f = H[5], g = H[6], h2 = H[7];
      for (j = 0; j < 64; j++) {
        var S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        var t1 = (h2 + S1 + ((e & f) ^ (~e & g)) + K[j] + w[j]) | 0;
        var S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        var t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
        h2 = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
      }
      H[0] = (H[0] + a) | 0; H[1] = (H[1] + b) | 0; H[2] = (H[2] + c) | 0; H[3] = (H[3] + d) | 0;
      H[4] = (H[4] + e) | 0; H[5] = (H[5] + f) | 0; H[6] = (H[6] + g) | 0; H[7] = (H[7] + h2) | 0;
    }
    var out = "";
    for (i = 0; i < 8; i++) out += ("00000000" + (H[i] >>> 0).toString(16)).slice(-8);
    return out;
  }

  function merchantIdFrom(name) {
    var slug = String(name || "").replace(/[^A-Za-z0-9_.:-]+/g, "-").replace(/^[^A-Za-z0-9]+/, "").replace(/-+$/, "").slice(0, 128);
    return /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(slug) ? slug : "merchant";
  }
  function originUrl() {
    try {
      var loc = window.location;
      if (!loc || (loc.protocol !== "https:" && loc.protocol !== "http:")) return undefined;
      var u = loc.origin + loc.pathname;
      return u.length <= 2048 && !/[\s\u0000-\u001f\u007f]/.test(u) ? u : undefined;
    } catch (e) {
      return undefined;
    }
  }

  function quoteSompi(cents, rate) {
    var m = /^(\d{1,9})(?:\.(\d{1,8}))?$/.exec(String(rate || "").trim());
    if (!m || typeof BigInt !== "function") return null;
    var frac = m[2] || "";
    while (frac.length < 8) frac += "0";
    var r = BigInt(m[1]) * BigInt(100000000) + BigInt(frac);
    if (r === BigInt(0)) return null;
    var num = BigInt(cents) * BigInt("100000000000000");
    return ((num + r - BigInt(1)) / r).toString();
  }

  function formatKas(sompi) {
    if (typeof sompi !== "string" || !/^\d{1,19}$/.test(sompi)) return "\u2014";
    var s = sompi;
    while (s.length < 9) s = "0" + s;
    var whole = s.slice(0, s.length - 8).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    var frac = s.slice(s.length - 8).replace(/0+$/, "");
    if (frac.length > 4) frac = frac.slice(0, 4);
    return whole + (frac ? "." + frac : "") + " KAS";
  }

  function canonical(value) {
    if (value === null || typeof value === "boolean" || typeof value === "string" || typeof value === "number") return JSON.stringify(value);
    if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
    var keys = Object.keys(value).filter(function (k) { return value[k] !== undefined; }).sort();
    return "{" + keys.map(function (k) { return JSON.stringify(k) + ":" + canonical(value[k]); }).join(",") + "}";
  }
  function prettySorted(value) {
    try { return JSON.stringify(JSON.parse(canonical(value)), null, 2); } catch (e) { return "{}"; }
  }

  function copyText(text, button) {
    function done() {
      if (!button) return;
      var original = button.getAttribute("data-label") || button.textContent;
      button.setAttribute("data-label", original);
      button.textContent = "Copied";
      setTimeout(function () { button.textContent = original; }, 1600);
    }
    function fallback() {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      try { document.execCommand("copy"); } catch (e) { /* ignore */ }
      document.body.removeChild(area);
      done();
    }
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, fallback);
    else fallback();
  }

  /** DOM builder: text only via textContent, never HTML strings. */
  function h(tag, props, children) {
    var el = document.createElement(tag);
    if (props) {
      for (var key in props) {
        if (!hasOwn(props, key)) continue;
        var v = props[key];
        if (v === undefined || v === null || v === false) continue;
        if (key === "text") el.textContent = String(v);
        else if (key === "className") el.className = v;
        else if (key.slice(0, 2) === "on" && typeof v === "function") el.addEventListener(key.slice(2), v);
        else el.setAttribute(key, String(v));
      }
    }
    if (children) {
      for (var i = 0; i < children.length; i++) {
        var c = children[i];
        if (c === null || c === undefined || c === false) continue;
        el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
      }
    }
    return el;
  }
  function svgMark(size) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(size));
    svg.setAttribute("height", String(size));
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M12 2 21 7v10l-9 5-9-5V7z");
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "2");
    var inner = document.createElementNS(ns, "path");
    inner.setAttribute("d", "M9 8v8M9 12l5-4M9 12l5 4");
    inner.setAttribute("fill", "none");
    inner.setAttribute("stroke", "currentColor");
    inner.setAttribute("stroke-width", "2");
    inner.setAttribute("stroke-linecap", "round");
    svg.appendChild(path);
    svg.appendChild(inner);
    return svg;
  }

  // ---- configuration ----------------------------------------------------------------------------------------
  function findOwnScript() {
    var cur = document.currentScript;
    if (cur && cur.getAttribute && /\/pay\/v1\/auto\.js(?:[?#]|$)/.test(cur.getAttribute("src") || "")) return cur;
    var list = document.querySelectorAll ? document.querySelectorAll("script[src*=\"/pay/v1/auto.js\"]") : [];
    return list && list.length ? list[list.length - 1] : null;
  }
  var ownScript = findOwnScript();
  function attr(name) { return ownScript && ownScript.getAttribute ? ownScript.getAttribute(name) : null; }
  function resolveApiBase() {
    var explicit = attr("data-api-base");
    var src = ownScript && ownScript.src ? ownScript.src : "";
    var raw = explicit || src;
    if (!raw) return "";
    try {
      var u = new URL(raw, window.location ? window.location.href : undefined);
      if (u.protocol !== "https:" && u.protocol !== "http:") return "";
      return explicit ? u.origin + u.pathname.replace(/\/+$/, "") : u.origin;
    } catch (e) {
      return "";
    }
  }
  var config = {
    merchant: clip(attr("data-merchant") || (document.title || "Merchant"), 80) || "Merchant",
    settlement: isRail(attr("data-settlement")) ? attr("data-settlement") : "usdc:base",
    address: (attr("data-address") || "").trim(),
    merchantId: "",
    demo: attr("data-demo") === "true",
    mode: "testnet",
    apiBase: resolveApiBase()
  };
  config.merchantId = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(attr("data-merchant-id") || "") ? attr("data-merchant-id") : merchantIdFrom(config.merchant);
  if (attr("data-mode") && attr("data-mode") !== "testnet" && window.console) {
    window.console.warn("[KasGate Pay] Only data-mode=\"testnet\" (Kaspa testnet-10) is supported; running in testnet mode.");
  }

  // ---- styles -----------------------------------------------------------------------------------------------
  var FONT = "-apple-system,BlinkMacSystemFont,\"SF Pro Text\",\"Segoe UI\",Roboto,Helvetica,Arial,sans-serif";
  var BUTTON_CSS = ":host{all:initial;display:inline-block;max-width:100%;vertical-align:middle;margin:8px 0 8px 10px}" +
    "*{box-sizing:border-box}" +
    "button{all:unset;box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:44px;max-width:100%;padding:10px 18px;border-radius:10px;background:#000;color:#fff;font:600 15px/1.2 " + FONT + ";cursor:pointer;text-align:center;border:1px solid rgba(255,255,255,.22);box-shadow:0 1px 2px rgba(0,0,0,.25);-webkit-tap-highlight-color:transparent}" +
    "button:hover{background:#1c1c1e}button:focus-visible{outline:3px solid #49eacb;outline-offset:2px}" +
    "@media (prefers-color-scheme:dark){button{background:#fff;color:#000;border-color:rgba(0,0,0,.12)}button:hover{background:#e5e5ea}}";
  var SHEET_CSS = ":host{all:initial}" +
    "*{box-sizing:border-box}" +
    ".backdrop{position:fixed;inset:0;z-index:2147483646;display:flex;align-items:flex-end;justify-content:center;background:rgba(0,0,0,.55);font-family:" + FONT + ";-webkit-font-smoothing:antialiased}" +
    ".sheet{position:relative;width:100%;max-width:440px;max-height:94vh;max-height:94dvh;overflow-x:hidden;overflow-y:auto;overscroll-behavior:contain;background:#f2f2f7;color:#1c1c1e;border-radius:18px 18px 0 0;padding:14px 16px 20px;padding-bottom:max(20px,env(safe-area-inset-bottom));box-shadow:0 -10px 40px rgba(0,0,0,.35)}" +
    "@media (min-width:640px){.backdrop{align-items:center;padding:24px}.sheet{border-radius:18px;max-height:90vh;box-shadow:0 20px 60px rgba(0,0,0,.45)}}" +
    ".grab{width:36px;height:5px;border-radius:3px;background:#c7c7cc;margin:0 auto 10px}" +
    ".head{display:flex;align-items:center;justify-content:space-between;gap:12px}" +
    ".brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:17px;min-width:0;flex-wrap:wrap}" +
    ".close{all:unset;box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;border-radius:22px;background:#e5e5ea;color:#3a3a3c;font-size:20px;cursor:pointer;flex:none}" +
    ".close:focus-visible,.btn:focus-visible,.link:focus-visible,input:focus-visible{outline:3px solid #0a84ff;outline-offset:2px}" +
    ".badge{display:inline-block;max-width:100%;border-radius:999px;padding:3px 9px;font-size:11px;font-weight:600;letter-spacing:.02em}" +
    ".tn{background:#fff4d6;color:#8a5a00}.rail{background:#e3f6f1;color:#06645a}.demo{background:#fde8e8;color:#9b1c1c}" +
    ".card{background:#fff;border-radius:12px;padding:12px 14px;margin-top:10px;min-width:0}" +
    ".row{display:flex;justify-content:space-between;align-items:baseline;gap:12px;padding:6px 0;border-bottom:1px solid #ececf0;font-size:14px;min-width:0}" +
    ".row:last-child{border-bottom:0}.k{color:#6c6c70;flex:none}.v{text-align:right;min-width:0;overflow-wrap:anywhere;word-break:break-word}" +
    ".total{font-size:28px;font-weight:700;letter-spacing:-.01em}.sub{font-size:13px;color:#6c6c70;margin-top:2px}" +
    ".mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;word-break:break-all;overflow-wrap:anywhere}" +
    ".addr{display:flex;align-items:center;gap:8px;margin-top:6px;min-width:0}.addr .mono{flex:1;min-width:0;background:#f2f2f7;border-radius:8px;padding:8px}" +
    ".btn{all:unset;box-sizing:border-box;display:flex;align-items:center;justify-content:center;gap:8px;width:100%;min-height:48px;border-radius:12px;font-weight:600;font-size:16px;cursor:pointer;text-align:center;padding:10px 14px}" +
    ".primary{background:#000;color:#fff}.primary:hover{background:#1c1c1e}.secondary{background:#e5e5ea;color:#1c1c1e}" +
    ".btn[disabled]{opacity:.5;cursor:default}" +
    ".link{all:unset;box-sizing:border-box;cursor:pointer;color:#0a84ff;font-size:13px;font-weight:600;padding:8px 10px;min-height:36px;border-radius:8px;flex:none}" +
    ".steps{list-style:none;margin:0;padding:0}" +
    ".step{display:flex;align-items:center;gap:10px;padding:7px 0;font-size:14px;color:#8e8e93}" +
    ".dot{flex:none;width:22px;height:22px;border-radius:11px;border:2px solid #c7c7cc;display:inline-flex;align-items:center;justify-content:center;font-size:12px;font-weight:700}" +
    ".step.active{color:#1c1c1e;font-weight:600}.step.active .dot{border-color:#0a84ff;color:#0a84ff}" +
    ".step.done{color:#1c1c1e}.step.done .dot{border-color:#34c759;background:#34c759;color:#fff}" +
    ".field{display:flex;flex-direction:column;gap:6px;margin-top:2px}" +
    "label{font-size:13px;color:#3a3a3c;font-weight:600}" +
    "input{box-sizing:border-box;width:100%;min-height:44px;border:1px solid #d1d1d6;border-radius:10px;padding:8px 10px;font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;background:#fff;color:#1c1c1e}" +
    ".msg{font-size:13px;margin-top:8px;overflow-wrap:anywhere}.msg:empty{display:none}.err{color:#c81e1e}.ok{color:#1f7a3a}.note{color:#6c6c70}" +
    "pre{margin:8px 0 0;max-height:260px;overflow:auto;background:#1c1c1e;color:#e5e5ea;border-radius:10px;padding:10px;font:11px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-all}" +
    "[hidden]{display:none!important}" +
    ".stack{display:grid;gap:8px;margin-top:12px}" +
    ".foot{margin-top:12px;font-size:11px;color:#8e8e93;text-align:center}";

  // ---- price detection --------------------------------------------------------------------------------------
  function priceSource(el) {
    var v = el.getAttribute("data-kasgate-price");
    if (v !== null && v !== "") return v;
    if (el.getAttribute("itemprop") === "price") {
      var content = el.getAttribute("content");
      if (content !== null && content !== "") return content;
    }
    return null;
  }
  function priceOf(el) {
    var tag = el.tagName ? el.tagName.toLowerCase() : "";
    var text = tag === "meta" || tag === "link" || tag === "input" ? "" : (el.textContent || "");
    return checkPrice(priceSource(el), text);
  }
  function itemName(el) {
    var direct = el.getAttribute("data-kasgate-item");
    if (direct) return clip(direct, 120);
    var holder = el.closest ? el.closest("[data-kasgate-item]") : null;
    if (holder) return clip(holder.getAttribute("data-kasgate-item"), 120);
    var scope = el.closest ? el.closest("[itemscope]") : null;
    var hops = 0;
    while (scope && hops < 4) {
      var nameEl = scope.querySelector("[itemprop=\"name\"]");
      if (nameEl) {
        var n = clip(nameEl.getAttribute("content") || nameEl.textContent || "", 120);
        if (n) return n;
      }
      scope = scope.parentElement ? scope.parentElement.closest("[itemscope]") : null;
      hops++;
    }
    return "Item";
  }
  function overlapsBound(el) {
    if (el.closest && el.closest("[" + BOUND_ATTR + "]")) return true;
    return !!(el.querySelector && el.querySelector("[" + BOUND_ATTR + "]"));
  }
  function makeButton(onClick, label) {
    var host = document.createElement("span");
    host.setAttribute("data-kasgate-pay-button", "");
    var root = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
    root.appendChild(h("style", { text: BUTTON_CSS }));
    var btn = h("button", { type: "button", "aria-label": label, onclick: function (e) { e.preventDefault(); e.stopPropagation(); onClick(); } }, [svgMark(18), "Pay with KasGate Pay"]);
    root.appendChild(btn);
    return host;
  }

  function scan(rootNode) {
    var root = rootNode && rootNode.querySelectorAll ? rootNode : document;
    var created = 0;
    for (var s = 0; s < PRICE_SELECTORS.length; s++) {
      var nodes = root.querySelectorAll(PRICE_SELECTORS[s]);
      for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        if (el.hasAttribute(BOUND_ATTR) || overlapsBound(el)) continue;
        if (el.closest && el.closest("[data-kasgate-pay-button],[data-kasgate-ignore]")) continue;
        var price = priceOf(el);
        if (!price) {
          el.setAttribute("data-kasgate-pay-rejected", "");
          continue;
        }
        el.removeAttribute("data-kasgate-pay-rejected");
        el.setAttribute(BOUND_ATTR, "1");
        var name = itemName(el);
        // The amount is re-read from the element on every click, never frozen at scan time.
        var btn = makeButton((function (target, n) {
          return function () {
            var now = target.isConnected === false ? null : priceOf(target);
            if (!now) {
              target.setAttribute("data-kasgate-pay-rejected", "");
              if (window.console) window.console.warn("[KasGate Pay] The price for \"" + n + "\" is missing, malformed or inconsistent; checkout was not opened.");
              return;
            }
            target.removeAttribute("data-kasgate-pay-rejected");
            openCheckout({ amount: now.amount, item: n });
          };
        })(el, name), "Pay for " + name + " with KasGate Pay");
        var tag = el.tagName ? el.tagName.toLowerCase() : "";
        if (tag === "meta" || tag === "link" || tag === "input") {
          var parent = el.parentNode;
          if (parent && parent.appendChild) parent.appendChild(btn);
        } else if (el.parentNode) {
          el.parentNode.insertBefore(btn, el.nextSibling);
        }
        created++;
      }
    }
    return created;
  }

  // ---- network ----------------------------------------------------------------------------------------------
  function api(path, method, body) {
    if (!config.apiBase || typeof fetch !== "function") return Promise.reject(new Error("no api base"));
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, 8000) : null;
    var init = { method: method || "GET", headers: { Accept: "application/json" }, credentials: "omit", cache: "no-store" };
    if (ctrl) init.signal = ctrl.signal;
    if (body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
    return fetch(config.apiBase + path, init).then(function (res) {
      if (timer) clearTimeout(timer);
      return res.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
        return { ok: res.ok, status: res.status, data: data };
      });
    }, function (err) { if (timer) clearTimeout(timer); throw err; });
  }
  function isSession(s) {
    return !!s && typeof s === "object" && typeof s.session_id === "string" && SESSION_RE.test(s.session_id) &&
      typeof s.deposit_address === "string" && (s.status === "pending" || s.status === "settled");
  }
  function sameAddress(format, x, y) {
    if (typeof x !== "string" || typeof y !== "string") return false;
    return format === "evm" ? x.toLowerCase() === y.toLowerCase() : x === y;
  }
  /**
   * A gateway session must describe the order this page asked for: a pay_<32 hex> id, a kaspatest: deposit
   * address, the same USD amount (within half a cent), the same rail and the same settlement address.
   */
  function checkSession(s, expected) {
    if (!isSession(s) || s.deposit_address.indexOf("kaspatest:") !== 0) return false;
    if (s.network !== undefined && s.network !== NETWORK) return false;
    if (!expected) return true;
    if (expected.sessionId && s.session_id !== expected.sessionId) return false;
    var got = parsePrice(typeof s.amount_usd === "number" ? String(s.amount_usd) : s.amount_usd);
    var want = parsePrice(expected.amount);
    if (!got || !want || Math.abs(got.cents - want.cents) > 0.5) return false;
    if (!isRail(expected.settlement)) return false;
    if (s.settlement_asset !== undefined || s.settlement_chain !== undefined) {
      if (String(s.settlement_asset).toLowerCase() + ":" + String(s.settlement_chain) !== expected.settlement) return false;
    }
    return sameAddress(RAILS[expected.settlement].format, s.settlement_address, String(expected.address || "").trim());
  }
  function errorText(res, fallback) {
    var d = res && res.data;
    var msg = d && typeof d.error === "string" ? d.error : d && typeof d.message === "string" ? d.message : fallback;
    return clip(msg, 200);
  }

  // ---- checkout sheet ---------------------------------------------------------------------------------------
  var sheet = null;

  function closeCheckout() {
    if (!sheet) return;
    if (sheet.poll) clearInterval(sheet.poll);
    for (var i = 0; i < sheet.timers.length; i++) clearTimeout(sheet.timers[i]);
    document.removeEventListener("keydown", sheet.onKey, true);
    if (sheet.host.parentNode) sheet.host.parentNode.removeChild(sheet.host);
    document.documentElement.style.overflow = sheet.prevOverflow;
    var back = sheet.returnFocus;
    sheet = null;
    if (back && back.focus) { try { back.focus(); } catch (e) { /* ignore */ } }
  }

  function toSafeInt(v) {
    var n = typeof v === "number" ? v : typeof v === "string" && /^\d{1,16}$/.test(v) ? Number(v) : NaN;
    return isFinite(n) && Math.floor(n) === n && n <= 9007199254740991 ? n : null;
  }

  function openCheckout(opts) {
    opts = opts || {};
    var price = parsePrice(opts.amount !== undefined ? opts.amount : opts.price);
    if (!price) throw new Error("KasGate Pay: invalid USD amount");
    var railId = isRail(opts.settlement) ? opts.settlement : config.settlement;
    var address = typeof opts.address === "string" && opts.address.trim() ? opts.address.trim() : config.address;
    var merchant = clip(typeof opts.merchant === "string" && opts.merchant ? opts.merchant : config.merchant, 80) || "Merchant";
    var merchantId = typeof opts.merchantId === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(opts.merchantId) ? opts.merchantId
      : (typeof opts.merchant === "string" && opts.merchant ? merchantIdFrom(merchant) : config.merchantId);
    var item = clip(typeof opts.item === "string" && opts.item ? opts.item : "Item", 200) || "Item";
    var wantDemo = typeof opts.demo === "boolean" ? opts.demo : config.demo;
    var asset = railId.split(":")[0].toUpperCase();
    var chain = railId.split(":")[1];
    closeCheckout();

    var host = document.createElement("div");
    host.setAttribute("data-kasgate-pay-sheet", "");
    var root = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
    root.appendChild(h("style", { text: SHEET_CSS }));

    var st = {
      host: host, root: root, timers: [], poll: null, mode: "pending", session: null, receipt: null, settling: false,
      prevOverflow: document.documentElement.style.overflow, returnFocus: document.activeElement, onKey: null
    };
    sheet = st;
    var rail = RAILS[railId];

    var closeBtn = h("button", { className: "close", type: "button", "aria-label": "Close KasGate Pay", text: "\u00d7", onclick: closeCheckout });
    var modeBadge = h("span", { className: "badge tn", text: "Testnet-10" });
    var kasEl = h("div", { className: "sub", text: "Fetching live TN10 KAS quote\u2026" });
    var rateEl = h("span", { className: "v", text: "\u2014" });
    var depositEl = h("div", { className: "mono", text: "Preparing\u2026" });
    var depositCopy = h("button", { className: "link", type: "button", text: "Copy", "aria-label": "Copy TN10 deposit address", onclick: function () {
      if (st.session) copyText(st.session.deposit_address, depositCopy);
    } });
    var statusEl = h("div", { className: "msg note", role: "status", "aria-live": "polite", text: "" });
    var payoutEl = h("div", { className: "msg note mono", "data-kasgate-payout": "" });
    var stepEls = [];
    var stepList = h("ol", { className: "steps", "aria-label": "Payment progress" });
    for (var i = 0; i < STEPS.length; i++) {
      var dot = h("span", { className: "dot", text: String(i + 1) });
      var li = h("li", { className: "step", "data-step": String(i + 1) }, [dot, h("span", { text: STEPS[i] })]);
      stepEls.push({ li: li, dot: dot });
      stepList.appendChild(li);
    }
    var simulateBtn = h("button", { className: "btn primary", type: "button", disabled: "disabled", hidden: "hidden", "data-kasgate-simulate": "", onclick: function () { simulate(); } }, [svgMark(18), "Simulate TN10 Payment"]);
    var txInput = h("input", { id: "kgp-txid", type: "text", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "64", placeholder: "64-character TN10 transaction id" });
    var txBtn = h("button", { className: "btn secondary", type: "button", disabled: "disabled", text: "Submit TN10 txid", onclick: function () { submitTxid(); } });
    var txMsg = h("div", { className: "msg", role: "status", "aria-live": "polite" });
    var retryBtn = h("button", { className: "btn primary", type: "button", hidden: "hidden", "data-kasgate-retry": "", text: "Retry", onclick: function () { openCheckout(opts); } });
    var txCard = h("div", { className: "card", "data-kasgate-txid": "" }, [
      h("div", { className: "field" }, [h("label", { for: "kgp-txid", text: "Already paid? Paste your TN10 txid" }), txInput]),
      h("div", { style: "margin-top:8px" }, [txBtn]),
      txMsg
    ]);
    var receiptPre = h("pre", { "aria-label": "kasgate-receipt-v1 JSON", tabindex: "0" });
    var receiptCopy = h("button", { className: "link", type: "button", text: "Copy JSON", onclick: function () { if (st.receipt) copyText(prettySorted(st.receipt), receiptCopy); } });
    var receiptNote = h("div", { className: "msg note" });
    var receiptCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-receipt": "" }, [
      h("div", { className: "head" }, [h("strong", { text: "kasgate-receipt-v1" }), receiptCopy]),
      receiptNote,
      receiptPre
    ]);

    var addressOk = validateAddress(railId, address);
    var sheetEl = h("div", { className: "sheet", role: "dialog", "aria-modal": "true", "aria-label": "KasGate Pay checkout" }, [
      h("div", { className: "grab", "aria-hidden": "true" }),
      h("div", { className: "head" }, [h("div", { className: "brand" }, [svgMark(22), h("span", { text: "KasGate Pay" }), modeBadge]), closeBtn]),
      h("div", { className: "card" }, [
        h("div", { className: "sub", text: merchant }),
        h("div", { text: item, style: "font-weight:600;font-size:15px;overflow-wrap:anywhere" }),
        h("div", { className: "total", text: "$" + price.amount }),
        kasEl
      ]),
      h("div", { className: "card" }, [
        h("div", { className: "row" }, [h("span", { className: "k", text: "Settlement" }), h("span", { className: "v" }, [h("span", { className: "badge rail", text: rail.badge })])]),
        h("div", { className: "row" }, [h("span", { className: "k", text: "Network" }), h("span", { className: "v", text: "Kaspa testnet-10" })]),
        h("div", { className: "row" }, [h("span", { className: "k", text: "Rate" }), rateEl]),
        h("div", { className: "row", style: "display:block" }, [
          h("span", { className: "k", text: rail.direct ? "Merchant KAS address" : "Merchant payout address (" + rail.label + ")" }),
          h("div", { className: "mono", style: "margin-top:4px", text: address || "Not configured" })
        ])
      ]),
      h("div", { className: "card" }, [
        h("div", { className: "k", style: "font-size:13px", text: "Send TN10 KAS to this deposit address" }),
        h("div", { className: "addr" }, [depositEl, depositCopy])
      ]),
      h("div", { className: "card" }, [stepList, statusEl, payoutEl]),
      h("div", { className: "stack" }, [simulateBtn, retryBtn]),
      txCard,
      receiptCard,
      h("div", { className: "foot", text: "Kaspa testnet-10 only. Test KAS has no value; no real funds move. Non-custodial: KAS settles on L1." })
    ]);
    var backdrop = h("div", { className: "backdrop", onclick: function (e) { if (e.target === backdrop) closeCheckout(); } }, [sheetEl]);
    root.appendChild(backdrop);
    document.body.appendChild(host);
    document.documentElement.style.overflow = "hidden";
    st.onKey = function (e) { if (e.key === "Escape") { e.stopPropagation(); closeCheckout(); } };
    document.addEventListener("keydown", st.onKey, true);
    try { closeBtn.focus(); } catch (e) { /* ignore */ }

    function alive() { return sheet === st; }
    function later(fn, ms) { st.timers.push(setTimeout(function () { if (alive()) fn(); }, ms)); }
    function setStatus(text, kind) { statusEl.textContent = text; statusEl.className = "msg " + (kind || "note"); }
    function setStep(completed) {
      for (var k = 0; k < stepEls.length; k++) {
        var s = stepEls[k];
        var state = k < completed ? "done" : k === completed ? "active" : "";
        s.li.className = "step" + (state ? " " + state : "");
        s.dot.textContent = k < completed ? "\u2713" : String(k + 1);
        if (k === completed) s.li.setAttribute("aria-current", "step"); else s.li.removeAttribute("aria-current");
      }
    }
    function enableActions(on) {
      var simOk = !st.settling && (st.mode === "demo" || (st.mode === "live" && st.session && st.session.demo === true));
      if (simOk) simulateBtn.removeAttribute("hidden"); else simulateBtn.setAttribute("hidden", "hidden");
      if (on) { simulateBtn.removeAttribute("disabled"); txBtn.removeAttribute("disabled"); }
      else { simulateBtn.setAttribute("disabled", "disabled"); txBtn.setAttribute("disabled", "disabled"); }
    }
    function showQuote(s, label) {
      kasEl.textContent = "\u2248 " + formatKas(String(s.quoted_sompi)) + " on testnet-10 (" + label + ")";
      rateEl.textContent = "1 KAS = $" + String(s.kas_usd_rate).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1") + (s.kas_usd_rate_source === "fallback" ? " (fallback rate)" : "");
      depositEl.textContent = s.deposit_address;
    }
    function stopPolling() { if (st.poll) { clearInterval(st.poll); st.poll = null; } }
    function issueReceipt(receipt) {
      st.receipt = receipt;
      setStep(4);
      receiptPre.textContent = prettySorted(receipt);
      var signed = st.mode === "live" && receipt.demo !== true && typeof receipt.gateway_signature === "string" && /^[0-9a-f]{128}$/.test(receipt.gateway_signature);
      receiptNote.textContent = signed
        ? "Issued and signed by the KasGate gateway (BIP-340, tag KasGate-Receipt-v1). This browser does not verify the signature: your server should verify it via GET /v1/pay/sessions/{session_id} before fulfilling."
        : "Local demo receipt: unsigned and not from the gateway (the payment backend was unreachable). Same fields and hashes as a live receipt. Never fulfil an order from it.";
      receiptCard.removeAttribute("hidden");
      setStatus("Paid. kasgate-receipt-v1 issued.", "ok");
      // kasgate-pay:receipt only ever carries gateway-issued receipts; local demo receipts use a separate event.
      var detail = { session_id: st.session ? st.session.session_id : null, receipt: JSON.parse(canonical(receipt)) };
      if (!signed) detail.demo = true;
      try { window.dispatchEvent(new CustomEvent(signed ? RECEIPT_EVENT : DEMO_RECEIPT_EVENT, { detail: detail })); } catch (e) { /* ignore */ }
      try { receiptCard.scrollIntoView({ block: "nearest" }); } catch (e) { /* ignore */ }
    }
    function describePayout(p) {
      if (!p || typeof p !== "object") return "";
      return "Payout: $" + clip(String(p.payout_amount_usd), 20) + " \u2192 " + clip(String(p.payout_asset), 16) + " on " + clip(String(p.payout_chain), 16) +
        " (" + clip(String(p.mode), 32) + ", " + clip(String(p.status), 32) + ")";
    }
    function animateSettled(s) {
      if (st.settling) return;
      st.settling = true;
      stopPolling();
      enableActions(false);
      txMsg.textContent = "";
      txMsg.className = "msg";
      txCard.setAttribute("hidden", "hidden");
      setStep(1);
      setStatus(s.settlement_kind === "sandbox_simulated" ? "Testnet payment simulated and verified." : "L1 payment verified on testnet-10.");
      later(function () {
        setStep(2);
        payoutEl.textContent = describePayout(s.payout);
        setStatus(rail.direct ? "KAS settled directly to the merchant." : "1:1 USD payout routed.");
        later(function () {
          if (s.receipt && typeof s.receipt === "object") issueReceipt(s.receipt);
          else { setStep(3); setStatus("Settled. The gateway has no receipt signing key configured, so no receipt was issued.", "ok"); }
        }, 600);
      }, 600);
    }
    function checkExpiry(s) {
      var t = Date.parse(s.expires_at);
      if (s.status === "pending" && isFinite(t) && Date.now() >= t) {
        stopPolling();
        enableActions(false);
        setStatus("This quote expired. Close and start a new checkout.", "err");
        return true;
      }
      return false;
    }
    function applySession(s) {
      if (!alive() || !checkSession(s, { amount: price.amount, settlement: railId, address: address, sessionId: st.session ? st.session.session_id : "" })) return;
      st.session = s;
      showQuote(s, st.mode === "demo" ? "demo quote" : "live quote");
      if (s.status === "settled") animateSettled(s);
      else checkExpiry(s);
    }

    // Demo fallback: mirrors the gateway's session, payout and receipt shapes locally (nothing is charged).
    function startDemo(reason) {
      st.mode = "demo";
      modeBadge.className = "badge demo";
      modeBadge.textContent = "Testnet demo";
      var now = new Date();
      var quoted = quoteSompi(price.cents, DEMO_KAS_USD_RATE);
      applySession({
        session_id: "pay_" + randomHex(16), status: "pending", network: NETWORK, merchant_id: merchantId, item_name: item, sku: null,
        origin_url: originUrl() || null, amount_usd: price.amount, quoted_sompi: quoted ? Number(quoted) : 0, kas_usd_rate: DEMO_KAS_USD_RATE,
        kas_usd_rate_source: "fallback", settlement_asset: asset, settlement_chain: chain, settlement_address: address,
        rail: asset + " on " + chain, deposit_address: rail.direct ? address : DEMO_DEPOSIT_ADDRESS, demo: true,
        created_at: now.toISOString(), expires_at: new Date(now.getTime() + 900000).toISOString(), settled_at: null,
        settlement_kind: null, txid: null, payout: null, receipt: null
      });
      setStep(0);
      enableActions(true);
      setStatus("Sandbox demo: " + reason + " Nothing is charged; do not send KAS to this address.", "note");
    }
    function settleDemo(txid) {
      var s = st.session;
      enableActions(false);
      setStatus("Broadcasting simulated TN10 payment\u2026");
      var ref = txid || sha256Hex(SANDBOX_REF_TAG + "\n" + s.session_id);
      var payout = {
        router: rail.direct ? "direct-kas-l1" : "tn10-sandbox-bridge",
        mode: rail.direct ? "direct_kas" : "swap_bridge_1to1_usd",
        network: NETWORK,
        payout_asset: asset,
        payout_chain: chain,
        payout_address: address,
        payout_amount_usd: price.amount,
        payout_amount_sompi: rail.direct ? s.quoted_sompi : null,
        payout_tx_ref: rail.direct ? ref : sha256Hex("kasgate-pay-sandbox-bridge-v1\n" + s.session_id),
        status: "simulated_settled"
      };
      var quote = {
        amount_usd: s.amount_usd, deposit_address: s.deposit_address, merchant_id: s.merchant_id, network: s.network,
        quoted_sompi: s.quoted_sompi, session_id: s.session_id, settlement_address: s.settlement_address,
        settlement_asset: s.settlement_asset, settlement_chain: s.settlement_chain
      };
      var settledAt = new Date().toISOString();
      var receipt = {
        endpoint_slug: "pay-sandbox/" + s.merchant_id,
        key_id: "demo-unsigned",
        request_sha256: sha256Hex(canonical(quote)),
        response_sha256: sha256Hex(canonical(payout)),
        response_status: 200,
        scheme: SCHEME,
        settled_at: settledAt,
        txid: ref,
        gateway_signature: null,
        demo: true
      };
      var settled = {};
      for (var key in s) if (hasOwn(s, key)) settled[key] = s[key];
      settled.status = "settled";
      settled.settled_at = settledAt;
      settled.settlement_kind = "sandbox_simulated";
      settled.txid = txid || null;
      settled.payout = payout;
      settled.receipt = receipt;
      later(function () { applySession(settled); }, 500);
    }
    function confirmLive(body) {
      enableActions(false);
      setStatus("Submitting to KasGate Pay\u2026");
      api("/api/pay/sessions/" + encodeURIComponent(st.session.session_id) + "/confirm", "POST", body).then(function (res) {
        if (!alive()) return;
        if (res.ok && checkSession(res.data, { amount: price.amount, settlement: railId, address: address, sessionId: st.session.session_id })) applySession(res.data);
        else { enableActions(true); setStatus(errorText(res, "Confirmation was not accepted."), "err"); }
      }, function () {
        if (!alive()) return;
        enableActions(true);
        setStatus("KasGate Pay is unreachable right now. Try again.", "err");
      });
    }
    function simulate() {
      if (st.receipt || st.settling || !st.session) return;
      if (st.mode === "live") confirmLive({ sandbox_simulate: true });
      else if (st.mode === "demo") settleDemo(null);
    }
    function submitTxid() {
      if (st.receipt || st.settling || !st.session) return;
      var value = (txInput.value || "").trim();
      if (!/^[0-9a-f]{64}$/.test(value)) {
        txMsg.textContent = "A TN10 txid is exactly 64 lowercase hex characters (0-9, a-f).";
        txMsg.className = "msg err";
        return;
      }
      txMsg.textContent = st.mode === "demo" ? "Accepted (sandbox demo: not checked on L1)." : "Checking on L1\u2026";
      txMsg.className = "msg ok";
      if (st.mode === "live") confirmLive({ txid: value });
      else settleDemo(value);
    }

    function showUnavailable(message) {
      st.mode = "unavailable";
      stopPolling();
      kasEl.textContent = "Checkout unavailable";
      depositEl.textContent = "\u2014";
      simulateBtn.setAttribute("hidden", "hidden");
      txCard.setAttribute("hidden", "hidden");
      retryBtn.removeAttribute("hidden");
      setStatus(message, "err");
    }

    setStep(0);
    if (!addressOk) {
      kasEl.textContent = "Checkout unavailable";
      setStatus("The merchant settlement address is missing or not a valid " + rail.label + " address.", "err");
      depositEl.textContent = "\u2014";
      return { close: closeCheckout };
    }
    setStatus("Preparing your TN10 quote\u2026");
    var unavailable = { unavailable: true };
    api("/api/pay/config", "GET").then(function (cfg) {
      if (!alive()) return null;
      if (!cfg.ok || !cfg.data || cfg.data.network !== NETWORK) throw unavailable;
      if (Array.isArray(cfg.data.supported_rails) && cfg.data.supported_rails.indexOf(railId) < 0) throw { user: true, message: rail.label + " is not enabled on this gateway." };
      var demo = wantDemo && cfg.data.sandbox_enabled === true && price.cents >= 50 && price.cents <= 25000;
      var body = {
        merchant_id: merchantId, item_name: item, amount_usd: price.amount, settlement_asset: asset, settlement_chain: chain,
        settlement_address: address, demo: demo
      };
      var origin = originUrl();
      if (origin) body.origin_url = origin;
      return api("/api/pay/sessions", "POST", body);
    }, function () { throw unavailable; }).then(function (res) {
      if (!alive() || res === null || res === undefined) return;
      if (!res.ok) {
        if (res.status >= 500 || res.status === 404) throw unavailable;
        throw { user: true, message: errorText(res, "This checkout could not be created.") };
      }
      if (!isSession(res.data)) throw unavailable;
      if (!checkSession(res.data, { amount: price.amount, settlement: railId, address: address })) throw { user: true, message: "The checkout session returned by KasGate Pay did not match this order, so it was not opened." };
      st.mode = "live";
      modeBadge.textContent = res.data.demo ? "Testnet-10 sandbox" : "Testnet-10 live";
      applySession(res.data);
      if (st.session.status === "pending" && !checkExpiry(st.session)) {
        enableActions(true);
        setStatus(st.session.demo ? "Waiting for your TN10 payment, or simulate one." : "Waiting for your TN10 payment\u2026");
      }
      st.poll = setInterval(function () {
        if (!alive() || !st.session || st.settling) return;
        api("/api/pay/sessions/" + encodeURIComponent(st.session.session_id), "GET").then(function (r) {
          if (r.ok && isSession(r.data)) applySession(r.data);
        }, function () { /* keep polling */ });
      }, 3000);
    }).catch(function (err) {
      if (!alive() || st.mode === "live") return;
      if (err && err.user) showUnavailable(clip(err.message ? String(err.message) : "This checkout could not be created.", 200));
      // Fail closed: a local simulation only runs when the merchant explicitly opted into demo mode.
      else if (wantDemo) startDemo("the KasGate Pay backend is not reachable from this gateway yet, so this is a local testnet simulation.");
      else showUnavailable("Checkout unavailable, try again");
    });
    return { close: closeCheckout };
  }

  function configure(next) {
    next = next || {};
    if (typeof next.merchant === "string" && clip(next.merchant, 80)) {
      config.merchant = clip(next.merchant, 80);
      if (typeof next.merchantId !== "string") config.merchantId = merchantIdFrom(config.merchant);
    }
    if (typeof next.merchantId === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(next.merchantId)) config.merchantId = next.merchantId;
    if (isRail(next.settlement)) config.settlement = next.settlement;
    if (typeof next.address === "string") config.address = next.address.trim();
    if (typeof next.demo === "boolean") config.demo = next.demo;
    return { merchant: config.merchant, merchantId: config.merchantId, settlement: config.settlement, address: config.address, demo: config.demo, mode: config.mode, apiBase: config.apiBase };
  }

  window.KasGatePay = {
    __kasgatePay: true,
    version: VERSION,
    network: NETWORK,
    openCheckout: openCheckout,
    close: closeCheckout,
    scan: scan,
    configure: configure,
    parsePrice: parsePrice,
    validateAddress: validateAddress,
    checkPrice: checkPrice,
    checkSession: checkSession,
    sha256Hex: sha256Hex
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { scan(); });
  else scan();
})();
`;
