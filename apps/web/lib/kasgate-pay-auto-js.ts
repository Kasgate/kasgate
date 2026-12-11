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
  var DEMO_KAS_USD_RATE = "0.08";
  var DEMO_DEPOSIT_ADDRESS = "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk";
  var MAX_CENTS = 10000000;
  var PRICE_SELECTORS = ["[data-kasgate-price]", "[itemprop=\"price\"]", ".kasgate-price", "[data-price]", ".price"];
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
    var m = /^(0|[1-9]\d{0,6})(?:\.(\d{1,2}))?$/.exec(text);
    if (!m) return null;
    var whole = Number(m[1]);
    var frac = (m[2] || "");
    while (frac.length < 2) frac += "0";
    var cents = whole * 100 + Number(frac);
    if (cents < 1 || cents > MAX_CENTS) return null;
    return { cents: cents, amount: String(whole) + "." + frac };
  }

  /** Visible text like "Price: $29.00" -> strict parse first, then exactly one "$X.XX" token. */
  function parsePriceText(text) {
    var direct = parsePrice(text);
    if (direct) return direct;
    if (typeof text !== "string" || text.length > 200) return null;
    if (/-\s*\$|\$\s*-/.test(text)) return null;
    var tokens = text.match(/\$\s?\d[\d,]*(?:\.\d+)?/g);
    if (!tokens || tokens.length !== 1) return null;
    return parsePrice(tokens[0]);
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
    mode: "testnet",
    apiBase: resolveApiBase()
  };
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
    v = el.getAttribute("data-price");
    if (v !== null && v !== "") return v;
    return null;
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
        var raw = priceSource(el);
        var price = raw !== null ? parsePrice(raw) : parsePriceText(el.textContent || "");
        if (!price) {
          el.setAttribute("data-kasgate-pay-rejected", "");
          continue;
        }
        el.removeAttribute("data-kasgate-pay-rejected");
        el.setAttribute(BOUND_ATTR, "1");
        var name = itemName(el);
        var btn = makeButton((function (p, n) {
          return function () { openCheckout({ amount: p.amount, item: n }); };
        })(price, name), "Pay $" + price.amount + " for " + name + " with KasGate Pay");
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
    return !!s && typeof s === "object" && typeof s.session_id === "string" && /^[A-Za-z0-9][A-Za-z0-9_-]{7,79}$/.test(s.session_id) &&
      typeof s.deposit_address === "string" && typeof s.status === "string";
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

  function openCheckout(opts) {
    opts = opts || {};
    var price = parsePrice(opts.amount !== undefined ? opts.amount : opts.price);
    if (!price) throw new Error("KasGate Pay: invalid USD amount");
    var railId = isRail(opts.settlement) ? opts.settlement : config.settlement;
    var address = typeof opts.address === "string" && opts.address.trim() ? opts.address.trim() : config.address;
    var merchant = clip(typeof opts.merchant === "string" && opts.merchant ? opts.merchant : config.merchant, 80) || "Merchant";
    var item = clip(typeof opts.item === "string" && opts.item ? opts.item : "Item", 120) || "Item";
    closeCheckout();

    var host = document.createElement("div");
    host.setAttribute("data-kasgate-pay-sheet", "");
    var root = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
    root.appendChild(h("style", { text: SHEET_CSS }));

    var st = {
      host: host, root: root, timers: [], poll: null, mode: "pending", session: null, receipt: null,
      prevOverflow: document.documentElement.style.overflow, returnFocus: document.activeElement,
      sompi: "0", rate: "", depositAddress: "", onKey: null
    };
    sheet = st;
    var rail = RAILS[railId];

    var closeBtn = h("button", { className: "close", type: "button", "aria-label": "Close KasGate Pay", text: "\u00d7", onclick: closeCheckout });
    var modeBadge = h("span", { className: "badge tn", text: "Testnet-10" });
    var kasEl = h("div", { className: "sub", text: "Fetching live TN10 KAS quote\u2026" });
    var rateEl = h("span", { className: "v", text: "\u2014" });
    var depositEl = h("div", { className: "mono", text: "Preparing\u2026" });
    var depositCopy = h("button", { className: "link", type: "button", text: "Copy", "aria-label": "Copy TN10 deposit address", onclick: function () {
      if (st.depositAddress) copyText(st.depositAddress, depositCopy);
    } });
    var statusEl = h("div", { className: "msg note", role: "status", "aria-live": "polite", text: "" });
    var stepEls = [];
    var stepList = h("ol", { className: "steps", "aria-label": "Payment progress" });
    for (var i = 0; i < STEPS.length; i++) {
      var dot = h("span", { className: "dot", text: String(i + 1) });
      var li = h("li", { className: "step", "data-step": String(i + 1) }, [dot, h("span", { text: STEPS[i] })]);
      stepEls.push({ li: li, dot: dot });
      stepList.appendChild(li);
    }
    var simulateBtn = h("button", { className: "btn primary", type: "button", disabled: "disabled", "data-kasgate-simulate": "", onclick: function () { simulate(); } }, [svgMark(18), "Simulate TN10 Payment"]);
    var txInput = h("input", { id: "kgp-txid", type: "text", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "64", placeholder: "64-character TN10 transaction id" });
    var txBtn = h("button", { className: "btn secondary", type: "button", disabled: "disabled", text: "Submit TN10 txid", onclick: function () { submitTxid(); } });
    var txMsg = h("div", { className: "msg", role: "status", "aria-live": "polite" });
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
      h("div", { className: "card" }, [stepList, statusEl]),
      h("div", { className: "stack" }, [simulateBtn]),
      h("div", { className: "card" }, [
        h("div", { className: "field" }, [h("label", { for: "kgp-txid", text: "Already paid? Paste your TN10 txid" }), txInput]),
        h("div", { style: "margin-top:8px" }, [txBtn]),
        txMsg
      ]),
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
    function completedFor(status) {
      return status === "l1_verified" ? 1 : status === "payout_routed" ? 2 : status === "receipt_issued" ? 4 : 0;
    }
    function setQuote(sompi, rate, label) {
      st.sompi = sompi;
      st.rate = rate;
      kasEl.textContent = "\u2248 " + formatKas(sompi) + " on testnet-10 (" + label + ")";
      rateEl.textContent = rate ? "1 KAS = $" + rate + (st.mode === "demo" ? " (demo rate)" : "") : "\u2014";
    }
    function setDeposit(addr) {
      st.depositAddress = addr;
      depositEl.textContent = addr;
    }
    function enableActions(on) {
      if (on) { simulateBtn.removeAttribute("disabled"); txBtn.removeAttribute("disabled"); }
      else { simulateBtn.setAttribute("disabled", "disabled"); txBtn.setAttribute("disabled", "disabled"); }
    }
    function issueReceipt(receipt) {
      st.receipt = receipt;
      setStep(4);
      enableActions(false);
      receiptPre.textContent = prettySorted(receipt);
      receiptNote.textContent = receipt.demo === true
        ? "Demo receipt: unsigned (sandbox mode has no gateway signing key), shaped exactly like a live receipt."
        : "Signed by the KasGate gateway (BIP-340, tagged hash KasGate-Receipt-v1 over the JCS of every field except gateway_signature).";
      receiptCard.removeAttribute("hidden");
      setStatus("Paid. kasgate-receipt-v1 issued.", "ok");
      try { window.dispatchEvent(new CustomEvent(RECEIPT_EVENT, { detail: JSON.parse(canonical(receipt)) })); } catch (e) { /* ignore */ }
      try { receiptCard.scrollIntoView({ block: "nearest" }); } catch (e) { /* ignore */ }
    }
    function applySession(s) {
      if (!alive() || !isSession(s)) return;
      st.session = s;
      setDeposit(s.deposit_address);
      if (typeof s.amount_sompi === "string" || typeof s.amount_sompi === "number") setQuote(String(s.amount_sompi), typeof s.kas_usd_rate === "string" ? s.kas_usd_rate : st.rate, "live quote");
      setStep(completedFor(s.status));
      if (s.status === "receipt_issued" && s.receipt && typeof s.receipt === "object") {
        if (st.poll) { clearInterval(st.poll); st.poll = null; }
        issueReceipt(s.receipt);
      } else if (s.status === "expired" || s.status === "failed") {
        if (st.poll) { clearInterval(st.poll); st.poll = null; }
        enableActions(false);
        setStatus(s.status === "expired" ? "This quote expired. Close and start again." : "Payment failed. Close and start again.", "err");
      } else if (s.status === "l1_verified") {
        setStatus("L1 payment verified. Routing the payout\u2026");
      } else if (s.status === "payout_routed") {
        setStatus(rail.direct ? "KAS settled to the merchant. Issuing receipt\u2026" : "1:1 USD payout routed. Issuing receipt\u2026");
      }
    }
    function startDemo(reason) {
      st.mode = "demo";
      modeBadge.className = "badge demo";
      modeBadge.textContent = "Testnet demo";
      setQuote(quoteSompi(price.cents, DEMO_KAS_USD_RATE) || "0", DEMO_KAS_USD_RATE, "demo quote");
      setDeposit(DEMO_DEPOSIT_ADDRESS);
      setStep(0);
      enableActions(true);
      setStatus("Sandbox demo: " + reason + " Nothing is charged; do not send KAS to the demo address.", "note");
    }
    function runDemo(txid) {
      enableActions(false);
      var sessionId = "demo_" + randomHex(12);
      var seq = [
        function () { setStep(1); setStatus("L1 payment verified (simulated)."); },
        function () { setStep(2); setStatus(rail.direct ? "KAS settled to the merchant (simulated)." : "1:1 USD payout routed (simulated)."); },
        function () {
          issueReceipt({
            scheme: SCHEME,
            payment_kind: "pay",
            key_id: "demo-unsigned",
            network: NETWORK,
            session_id: sessionId,
            merchant: merchant,
            item: item,
            amount_usd: price.amount,
            amount_sompi: st.sompi,
            kas_usd_rate: st.rate,
            settlement: railId,
            settlement_address: address,
            deposit_address: st.depositAddress,
            payout_status: rail.direct ? "direct" : "routed",
            txid: txid,
            settled_at: new Date().toISOString(),
            gateway_signature: null,
            demo: true
          });
        }
      ];
      setStatus("Broadcasting simulated TN10 payment\u2026");
      for (var k = 0; k < seq.length; k++) {
        (function (fn, delay) {
          st.timers.push(setTimeout(function () { if (alive()) fn(); }, delay));
        })(seq[k], 650 * (k + 1));
      }
    }
    function confirmLive(body) {
      enableActions(false);
      setStatus("Submitting to KasGate Pay\u2026");
      api("/api/pay/sessions/" + encodeURIComponent(st.session.session_id) + "/confirm", "POST", body).then(function (res) {
        if (!alive()) return;
        if (res.ok && isSession(res.data)) { applySession(res.data); if (st.session.status === "awaiting_payment") enableActions(true); }
        else { enableActions(true); setStatus(errorText(res, "Confirmation was not accepted."), "err"); }
      }, function () {
        if (!alive()) return;
        enableActions(true);
        setStatus("KasGate Pay is unreachable right now. Try again.", "err");
      });
    }
    function simulate() {
      if (st.receipt) return;
      if (st.mode === "live") confirmLive({ simulate: true });
      else if (st.mode === "demo") runDemo(randomHex(32));
    }
    function submitTxid() {
      if (st.receipt) return;
      var value = (txInput.value || "").trim();
      if (!/^[0-9a-f]{64}$/.test(value)) {
        txMsg.textContent = "A TN10 txid is exactly 64 lowercase hex characters (0-9, a-f).";
        txMsg.className = "msg err";
        return;
      }
      txMsg.textContent = st.mode === "demo" ? "Accepted (sandbox demo: not checked on L1)." : "Checking on L1\u2026";
      txMsg.className = "msg ok";
      if (st.mode === "live") confirmLive({ txid: value });
      else runDemo(value);
    }

    setStep(0);
    if (!addressOk) {
      kasEl.textContent = "Checkout unavailable";
      setStatus("The merchant settlement address is missing or not a valid " + rail.label + " address.", "err");
      depositEl.textContent = "\u2014";
      return { close: closeCheckout };
    }
    setStatus("Preparing your TN10 quote\u2026");
    api("/api/pay/config", "GET").then(function (cfg) {
      if (!alive()) return null;
      if (!cfg.ok || !cfg.data || cfg.data.network !== NETWORK) throw new Error("config");
      if (typeof cfg.data.kas_usd_rate === "string") { st.rate = cfg.data.kas_usd_rate; rateEl.textContent = "1 KAS = $" + cfg.data.kas_usd_rate; }
      return api("/api/pay/sessions", "POST", {
        merchant: merchant, item: item, amount_usd: price.amount, settlement: railId, settlement_address: address, mode: "testnet"
      });
    }).then(function (res) {
      if (!alive() || res === null || res === undefined) return;
      if (!res.ok || !isSession(res.data)) throw new Error("session");
      st.mode = "live";
      modeBadge.textContent = "Testnet-10 live";
      applySession(res.data);
      if (st.session.status === "awaiting_payment") {
        enableActions(true);
        setStatus("Waiting for your TN10 payment\u2026");
      }
      st.poll = setInterval(function () {
        if (!alive() || !st.session) return;
        api("/api/pay/sessions/" + encodeURIComponent(st.session.session_id), "GET").then(function (r) {
          if (r.ok && isSession(r.data)) applySession(r.data);
        }, function () { /* keep polling */ });
      }, 3000);
    }).catch(function () {
      if (alive() && st.mode !== "live") startDemo("the KasGate Pay backend is not reachable from this gateway yet, so this is a local testnet simulation.");
    });
    return { close: closeCheckout };
  }

  function configure(next) {
    next = next || {};
    if (typeof next.merchant === "string" && clip(next.merchant, 80)) config.merchant = clip(next.merchant, 80);
    if (isRail(next.settlement)) config.settlement = next.settlement;
    if (typeof next.address === "string") config.address = next.address.trim();
    return { merchant: config.merchant, settlement: config.settlement, address: config.address, mode: config.mode, apiBase: config.apiBase };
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
    validateAddress: validateAddress
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { scan(); });
  else scan();
})();
`;
