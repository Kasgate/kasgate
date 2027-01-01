/**
 * Source of https://testnet.kasgate.app/pay/v1/auto.js and https://kasgate.app/pay/v1/auto.js (served by
 * app/pay/v1/auto.js/route.ts for the build's NEXT_PUBLIC_KASPA_NETWORK).
 * Zero-dependency vanilla JS. Every string from the page, the merchant or the API is rendered with textContent;
 * the script never builds HTML from strings. On kaspa:testnet-10 it also offers the demo / sandbox simulation; on
 * kaspa:mainnet it is live-only (kaspa: addresses, no demo, no simulated payments).
 */
import { KASGATE_PAY_QR_JS } from "./kasgate-pay-qr-js";
import type { KaspaNetwork } from "./types";
import { EXCHANGE_PAY_COPY } from "./exchange-pay-copy";

export interface KasgatePayAutoJsOptions {
  /** True only when FIAT_ONRAMP_URL is configured as a safe public https URL on the server. */
  buyKasEnabled?: boolean;
}

/** The auto.js source for one Kaspa network (testnet-10 unless "kaspa:mainnet" is passed). */
export function kasgatePayAutoJs(network: KaspaNetwork = "kaspa:testnet-10", options?: KasgatePayAutoJsOptions): string {
  const net: KaspaNetwork = network === "kaspa:mainnet" ? "kaspa:mainnet" : "kaspa:testnet-10";
  const buyKasEnabled = Boolean(options?.buyKasEnabled);
  return String.raw`(function () {
  "use strict";
  if (typeof window === "undefined" || typeof document === "undefined") return;
  if (window.KasGatePay && window.KasGatePay.__kasgatePay === true) {
    try { window.KasGatePay.scan(); } catch (e) { /* ignore */ }
    return;
  }

  var VERSION = "1.0.0";
  var EXCHANGE_PAY_COPY = ${JSON.stringify(EXCHANGE_PAY_COPY)};
  var NETWORK = ${JSON.stringify(net)};
  var BUY_KAS_ENABLED = ${buyKasEnabled ? "true" : "false"};
  var TESTNET_FAUCET_URL = "https://faucet-tn10.kaspanet.io/";
  // Network-derived wording and address prefix. Demo / sandbox flows exist only on testnet-10.
  var IS_MAINNET = NETWORK === "kaspa:mainnet";
  var KASPA_HRP = IS_MAINNET ? "kaspa" : "kaspatest";
  var NET_NAME = IS_MAINNET ? "Kaspa mainnet" : "Kaspa testnet-10";
  var NET_SHORT = IS_MAINNET ? "mainnet" : "testnet-10";
  var NET_TAG = IS_MAINNET ? "" : "TN10 ";
  var DOUBLE_PREFIX_RE = /^(?:kaspa|kaspatest|kaspadev|kaspasim):(?:kaspa|kaspatest|kaspadev|kaspasim):/i;
  var FIAT_REDIRECT_AMOUNT_RE = /^\d{1,6}(?:\.\d{1,2})?$/;
  var IN_APP_WEBVIEW_RE = /\b(?:GSA\/|FBAN|FBAV|Instagram|Twitter|Line\/)\b|;\s*wv\)/i;
  var QR_WALLET_CLARITY_COPY = "Use Amount QR for Kaspa native wallets like Kaspium, or Plain address QR for Tangem, Ledger, and other wallets.";
  var WALLET_FALLBACK_HINT = IS_MAINNET
    ? "Using Tangem, Ledger, or a wallet that does not open kaspa: links? Switch to Plain address QR or copy the address and exact KAS amount below. Kaspa native wallets like Kaspium work with Amount QR."
    : "Using Tangem, Ledger, or a wallet that does not open kaspatest: links? Switch to Plain address QR or copy the Testnet address and exact KAS amount below. Kaspa native wallets like Kaspium work with Amount QR.";
  var TESTNET_ONRAMP_NOTE = "On Mainnet, this opens our non custodial card on ramp with your exact USD amount prefilled.";
  var SCHEME = "kasgate-receipt-v1";
  var RECEIPT_EVENT = "kasgate-pay:receipt";
  var DEMO_RECEIPT_EVENT = "kasgate-pay:demo-receipt";
  var ITEMIZED_EVENT = "kasgate-pay:itemized-receipt";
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
    "kas:kaspa": { label: "Direct KAS (" + NET_SHORT + ")", badge: "Direct KAS", format: "kaspatest", direct: true }
  };
  // Plain-language progress (no chain jargon); step 3 reads "Settling USDC" / "Settling USDT" on stablecoin payouts.
  var STEPS = ["Waiting for payment", "Confirming on Kaspa", "Settling payout", "Paid"];
  // Official Kaspa coin brand mark (kaspa.org/assets "Icon / Green"; geometry verbatim, viewBox cropped to the coin).
  var KASPA_GREEN = "#70C7BA";
  var KASPA_COIN_VIEWBOX = "41.5 41.5 114 114";
  var KASPA_COIN_PATH = "M149.42,76.34c-2.8-6.76-7.22-13.03-12.32-18.12-5.08-5.1-11.61-8.91-18.38-11.71-6.51-2.71-13.78-4.07-21.28-4.07s-15.21.27-21.72,2.98c-6.76,2.8-12.42,8.12-17.51,13.22-5.1,5.1-11.02,10.51-13.82,17.26-2.71,6.53-1.83,14.48-1.83,21.99s.55,14.85,3.26,21.38c2.8,6.76,8.52,11.54,13.6,16.64,5.1,5.1,9.71,11.18,16.47,13.98,6.53,2.71,14.04,4.55,21.54,4.55s14.87-2.22,21.4-4.94c6.75-2.8,12.86-7.18,17.96-12.27,5.1-5.1,9.19-11.32,12.01-18.08,2.7-6.51,5.79-13.76,5.79-21.26s-2.48-15-5.19-21.53ZM113.16,129.83l-11.88-1.75,3.39-23-24.87,19.16-7.32-9.56,21.82-16.8-21.82-16.81,7.32-9.56,24.87,19.16-3.39-22.99,11.88-1.77,4.73,31.98-4.73,31.96Z";
  // Wave 4C non-custodial stablecoin checkout (gateway /v1/pay/stablecoin/*, MockSwapProvider on testnet-10).
  var STABLE_RAILS = {
    "direct:kas": { label: "Direct KAS", sub: "Standard KAS checkout", asset: "KAS", chain: NET_NAME, stable: false },
    "base:usdc": { label: "USDC on Base", sub: "Merchant gets USDC", asset: "USDC", chain: "Base", stable: true, payoutRail: "usdc:base" },
    "base:usdt": { label: "USDT on Base", sub: "Merchant gets USDT", asset: "USDT", chain: "Base", stable: true, payoutRail: "usdt:base" },
    "bnb:usdt": { label: "USDT on BNB Chain", sub: "Merchant gets USDT", asset: "USDT", chain: "BNB Smart Chain", stable: true, payoutRail: "usdt:bnb" },
    "solana:usdt": { label: "USDT on Solana", sub: "Merchant gets USDT", asset: "USDT", chain: "Solana", stable: true, payoutRail: "usdt:solana" },
    "tron:usdt": { label: "USDT on TRC20", sub: "Merchant gets USDT", asset: "USDT", chain: "TRON (TRC20)", stable: true, payoutRail: "usdt:trc20" }
  };
  // tron:usdt (USDT on TRC20) is retired: Direct KAS and USDC on Base are offered.
  var STABLE_ORDER = ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"];
  // Mainnet: USDT on BNB, Base and Solana are shown as disabled "Coming soon" options (USDC on Solana is removed).
  var COMING_SOON_RAILS = [];
  var COMING_SOON_SETTLEMENTS = [];
  var COMING_SOON_TEXT = "Coming soon";
  // Rail ids are matched case- and whitespace-insensitively (" USDT:BNB " is usdt:bnb), so a coming-soon rail is never missed.
  function railNorm(id) { return typeof id === "string" ? id.trim().toLowerCase() : id; }
  function isComingSoonSettlement(id) { return typeof id === "string" && COMING_SOON_SETTLEMENTS.indexOf(railNorm(id)) >= 0; }
  // kUSDT on Kaspa L1 (direct KCC-20): enabled and experimental on Kaspa testnet-10 only; disabled and "Coming soon
  // on Mainnet" on kaspa:mainnet, where an embed naming it is refused, never swapped.
  var KUSDT_ENABLED = !IS_MAINNET && NETWORK === "kaspa:testnet-10";
  var KUSDT_STATUS = "Testnet 10 experimental";
  var KUSDT_SUB = "Direct Kaspa L1 settlement in kUSDT through a KCC-20 covenant, with 6 decimals and no cross chain swap. Experimental on Testnet 10.";
  var SUPPORTED_CURRENCIES = ["USD", "EUR", "GBP", "CAD", "AUD", "JPY", "CHF", "NZD", "SGD", "HKD", "SEK", "NOK", "DKK", "RON"];
  function normCurrency(v) {
    if (typeof v !== "string") return "USD";
    var c = v.trim().toUpperCase();
    return SUPPORTED_CURRENCIES.indexOf(c) >= 0 ? c : "USD";
  }
  function formatFiat(amount, currency) {
    var c = normCurrency(currency);
    var n = typeof amount === "number" ? amount : Number(String(amount || "").trim());
    if (!isFinite(n)) return String(amount || "") + " " + c;
    var dec = c === "JPY" ? 0 : 2;
    var str = n.toFixed(dec);
    if (c === "USD") return "$" + str + " USD";
    if (c === "EUR") return "€" + str + " EUR";
    if (c === "GBP") return "£" + str + " GBP";
    if (c === "JPY") return "¥" + str + " JPY";
    if (c === "RON") return str + " lei RON";
    return str + " " + c;
  }
  function parseFiatPrice(raw, currency) {
    var c = normCurrency(currency);
    if (c === "USD") return parsePrice(raw);
    var text = typeof raw === "number" ? (isFinite(raw) ? String(raw) : "") : typeof raw === "string" ? raw.trim() : "";
    if (!text) return null;
    text = text.replace(/,/g, "");
    if (c === "JPY") {
      if (!/^[1-9][0-9]{0,8}$/.test(text)) return null;
      return { cents: Number(text) * 100, amount: text };
    }
    var m = /^(?:0|[1-9][0-9]{0,6})(?:.([0-9]{1,2}))?$/.exec(text);
    if (!m) return null;
    var num = Number(text);
    if (!isFinite(num) || num <= 0 || num > 1000000) return null;
    return { cents: Math.round(num * 100), amount: num.toFixed(2) };
  }
  var KUSDT_COVENANT_ID = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb";
  var KUSDT_IDS = ["kusdt:kaspa", "kaspa:kusdt", "kusdt"];
  function isKusdtSettlement(id) { return typeof id === "string" && KUSDT_IDS.indexOf(railNorm(id)) >= 0; }
  var SWAP_STATUSES = ["created", "waiting", "confirming", "exchanging", "sending", "finished", "failed", "refunded", "expired"];
  var SWAP_STEPS = ["Waiting for payment", "Confirming on Kaspa", "Exchanging", "Sending payout", "Finished"];
  var HOLD_STATUSES = ["verifying", "hold"];
  var BETA_DEFAULT = { checkout: "250", merchant: "2500", global: "10000" };
  var FEE_BPS_DEFAULT = 75;
  var FEE_MIN_DEFAULT = "20000000";
  var MOCK_SPREAD_BPS = 50;
  var UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  var STABLE_EVENT = "kasgate-pay:stablecoin-settled";
  var REFUND_HELP = "A " + NET_NAME + " address you own (" + KASPA_HRP + ":\u2026). If the swap cannot complete, the provider refunds your KAS here. Never enter a KasGate treasury, exchange deposit or merchant address.";
  var PAY_FEE_RULE = "0% under 26.67 KAS, 0.75% from 26.67 KAS";
  var SWAP_SPREAD_LABEL = "Swap spread";
  // Typical Kaspa L1 network fee (estimate only; the buyer's wallet sets the real fee and pays it to miners at cost).
  var L1_FEE_ESTIMATE_SOMPI = "10000";
  // Legal pages live on the KasGate web origin that serves this script, never on a gateway API host (data-api-base).
  var LEGAL_ORIGIN = "https://kasgate.app";
  // QR encoder (lib/qr.ts compiled by esbuild; defines KGQR.encodeQr / KGQR.qrSvgPath inside this closure only).
  ${KASGATE_PAY_QR_JS}

  // ---- helpers ------------------------------------------------------------------------------------------------
  function hasOwn(obj, key) { return Object.prototype.hasOwnProperty.call(obj, key); }
  function isRail(id) { return typeof id === "string" && hasOwn(RAILS, id); }
  // usdt:trc20 (USDT on TRON) and usdc:solana (USDC on Solana) are removed for new checkouts; kept in RAILS so past sessions still display.
  var RETIRED_RAILS = ["usdt:trc20", "usdc:solana"];
  function isOfferedRail(id) { return isRail(id) && RETIRED_RAILS.indexOf(id) < 0; }
  // A merchant embed that names a coming-soon rail is not payable: never silently swap it for another rail.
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
    var prefix = KASPA_HRP, i, j;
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
    var m = new RegExp("^" + KASPA_HRP + ":([qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61}|[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{63})$").exec(a);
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
  // ---- order metadata, rate lock, fees, itemized receipts ------------------------------------------------------
  var ORDER_REF_RE = /^[A-Za-z0-9][A-Za-z0-9_.:#\/-]{0,127}$/;
  var SKU_RE = /^[A-Za-z0-9][A-Za-z0-9_.:\/-]{0,63}$/;
  var ITEMIZED_SCHEME = "kasgate-pay-itemized-receipt-v1";
  var RECEIPT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
  var HEX64 = /^[0-9a-f]{64}$/;
  var HEX128 = /^[0-9a-f]{128}$/;
  var SETTLE_HASH = /^(?:0x)?[0-9a-fA-F]{64}$|^[1-9A-HJ-NP-Za-km-z]{43,88}$/;
  var RATE_RE = /^\d{1,9}(?:\.\d{1,12})?$/;
  var ITEM_KEYS = { name: 1, sku: 1, quantity: 1, unit_usd: 1 };
  var MAX_ITEMS = 50;
  var MAX_ITEMS_JSON = 8000;
  function orderRef(v) { return typeof v === "string" && ORDER_REF_RE.test(v) ? v : ""; }
  function skuOf(v) { return typeof v === "string" && SKU_RE.test(v) ? v : ""; }
  /**
   * data-items: bounded JSON array of {name, sku?, quantity, unit_usd}. Returns null when absent, false when invalid,
   * else { items, cents } with normalised unit prices and the integer total in cents.
   */
  function parseItems(raw) {
    if (raw === null || raw === undefined || raw === "") return null;
    var list = raw;
    if (typeof raw === "string") {
      if (raw.length > MAX_ITEMS_JSON) return false;
      try { list = JSON.parse(raw); } catch (e) { return false; }
    }
    if (!Array.isArray(list) || list.length < 1 || list.length > MAX_ITEMS) return false;
    var out = [], total = 0;
    for (var i = 0; i < list.length; i++) {
      var it = list[i];
      if (!it || typeof it !== "object" || Array.isArray(it)) return false;
      for (var k in it) if (hasOwn(it, k) && !hasOwn(ITEM_KEYS, k)) return false;
      if (typeof it.name !== "string" || !it.name.trim() || it.name.length > 200 || /[\u0000-\u001f\u007f]/.test(it.name)) return false;
      if (typeof it.quantity !== "number" || Math.floor(it.quantity) !== it.quantity || it.quantity < 1 || it.quantity > 10000) return false;
      if (typeof it.unit_usd === "string" && !/^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$/.test(it.unit_usd)) return false;
      var unit = parsePrice(it.unit_usd);
      if (!unit) return false;
      var line = { name: it.name.trim(), quantity: it.quantity, unit_usd: unit.amount };
      if (it.sku !== undefined && it.sku !== null) {
        if (!skuOf(it.sku)) return false;
        line.sku = it.sku;
      }
      total += unit.cents * it.quantity;
      out.push(line);
    }
    return { items: out, cents: total };
  }
  function isRefundAddress(v) {
    return typeof v === "string" && (validateAddress("kas:kaspa", v) || validateAddress("usdc:base", v) || validateAddress("usdt:solana", v));
  }
  /** "MM:SS" countdown (minutes capped at 99). */
  function formatCountdown(seconds) {
    var s = typeof seconds === "number" && isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
    if (s > 5999) s = 5999;
    var mm = Math.floor(s / 60), ss = s % 60;
    return (mm < 10 ? "0" : "") + mm + ":" + (ss < 10 ? "0" : "") + ss;
  }
  function kasToSompi(v) {
    var t = typeof v === "number" && isFinite(v) ? String(v) : v;
    if (typeof t !== "string" || typeof BigInt !== "function") return null;
    var m = /^(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,8}))?$/.exec(t.trim());
    if (!m) return null;
    var frac = m[2] || "";
    while (frac.length < 8) frac += "0";
    return BigInt(m[1]) * BigInt(100000000) + BigInt(frac);
  }
  function sompiToKas(n) {
    var s = n.toString();
    var neg = s.charAt(0) === "-";
    if (neg) s = s.slice(1);
    while (s.length < 9) s = "0" + s;
    var frac = s.slice(s.length - 8).replace(/0+$/, "");
    return (neg ? "-" : "") + s.slice(0, s.length - 8) + (frac ? "." + frac : "");
  }
  /** Fallback platform fee when the session has none: 0% under 26.67 KAS, ceil(0.75%) from 26.67 KAS. */
  function platformFee(gross) {
    if (gross <= BigInt(0)) return BigInt(0);
    var pct = (gross * BigInt(FEE_BPS_DEFAULT) + BigInt(9999)) / BigInt(10000);
    if (pct < BigInt(20000000)) return BigInt(0); // waived under 26.67 KAS (below the 0.2 KAS minimum)
    return pct > gross ? gross : pct;
  }
  function pickStr(v, re) { return typeof v === "string" && re.test(v) ? v : null; }
  /**
   * The gateway's itemized_receipt exactly as received (same keys, values and key order), or null. Copy / Download JSON
   * serialise this object, never the display view, so verification against the gateway's canonical JSON keeps working.
   */
  function rawItemized(s) {
    if (!s || typeof s !== "object") return null;
    var ir = s.itemized_receipt;
    return ir && typeof ir === "object" && !Array.isArray(ir) ? ir : null;
  }
  function verbatimJson(value) {
    try { return JSON.stringify(value, null, 2); } catch (e) { return "{}"; }
  }
  /**
   * Itemized receipt DISPLAY view of a settled session: the gateway's itemized_receipt fields when present
   * (format-checked), else values derived from the session. Null for sessions that are not settled.
   */
  function buildItemized(s) {
    if (!s || typeof s !== "object" || s.status !== "settled" || !SESSION_RE.test(String(s.session_id)) || typeof BigInt !== "function") return null;
    var ir = s.itemized_receipt && typeof s.itemized_receipt === "object" && !Array.isArray(s.itemized_receipt) ? s.itemized_receipt : {};
    var quoted = toSafeInt(s.quoted_sompi);
    var amount = kasToSompi(ir.kas_amount);
    if (amount === null) amount = quoted !== null ? BigInt(quoted) : BigInt(0);
    var fee = kasToSompi(ir.platform_fee_kas);
    if (fee === null) fee = kasToSompi(s.platform_fee_kas);
    if (fee === null) fee = platformFee(amount);
    var net = kasToSompi(ir.net_settlement_kas);
    if (net === null) net = kasToSompi(s.net_settlement_kas);
    if (net === null) net = amount > fee ? amount - fee : BigInt(0);
    var parsedItems = parseReceiptItems(ir.line_items || s.line_items || null);
    var gross = parsePrice(typeof ir.gross_usd === "string" ? ir.gross_usd : s.amount_usd);
    var rc = s.receipt && typeof s.receipt === "object" && !Array.isArray(s.receipt) ? s.receipt : null;
    var kind = typeof ir.settlement_mode === "string" ? ir.settlement_mode : typeof s.settlement_mode === "string" ? s.settlement_mode : s.settlement_kind === "sandbox_simulated" ? "tn10_sandbox" : typeof s.settlement_kind === "string" ? s.settlement_kind : null;
    var sandbox = kind !== null ? kind === "tn10_sandbox" : !!(s.payout && s.payout.status === "simulated_settled");
    var sig = pickStr(ir.signature, HEX128) || (rc ? pickStr(rc.gateway_signature, HEX128) : null);
    var keyId = pickStr(ir.key_id, HEX64) || (rc ? pickStr(rc.key_id, HEX64) : null);
    return {
      scheme: ITEMIZED_SCHEME,
      network: NETWORK,
      receipt_id: pickStr(ir.receipt_id, RECEIPT_ID_RE) || pickStr(s.receipt_id, RECEIPT_ID_RE),
      session_id: s.session_id,
      order_id: orderRef(ir.order_id) || orderRef(s.order_id) || null,
      invoice_id: orderRef(ir.invoice_id) || orderRef(s.invoice_id) || null,
      line_items: parsedItems ? parsedItems.items : [],
      gross_usd: gross ? gross.amount : "0.00",
      kas_amount: sompiToKas(amount),
      kas_usd_rate: pickStr(ir.kas_usd_rate, RATE_RE) || pickStr(s.kas_usd_rate, RATE_RE) || "0",
      platform_fee_kas: sompiToKas(fee),
      net_settlement_kas: sompiToKas(net),
      settlement_asset: typeof s.settlement_asset === "string" ? s.settlement_asset.slice(0, 16) : "",
      settlement_chain: typeof s.settlement_chain === "string" ? s.settlement_chain.slice(0, 32) : "",
      kas_tx_id: pickStr(ir.kas_tx_id, HEX64) || pickStr(s.kas_tx_id, HEX64) || pickStr(s.txid, HEX64) || (rc ? pickStr(rc.txid, HEX64) : null),
      settlement_tx_hash: pickStr(ir.settlement_tx_hash, SETTLE_HASH) || pickStr(s.settlement_tx_hash, SETTLE_HASH) || (s.payout && typeof s.payout === "object" ? pickStr(s.payout.payout_tx_ref, SETTLE_HASH) : null),
      settlement_mode: kind,
      tn10_sandbox: sandbox,
      issued_at_utc: typeof ir.issued_at_utc === "string" && isFinite(Date.parse(ir.issued_at_utc)) ? ir.issued_at_utc : typeof s.settled_at === "string" ? s.settled_at : null,
      proof: {
        signed: !!(sig && keyId),
        key_id: keyId,
        signature: sig,
        request_sha256: rc ? pickStr(rc.request_sha256, HEX64) : null,
        response_sha256: rc ? pickStr(rc.response_sha256, HEX64) : null,
        receipt_scheme: rc && rc.scheme === SCHEME ? SCHEME : null
      }
    };
  }

  /**
   * Receipt DISPLAY parsing with the gateway's limits (up to 100 lines, quantity 1-1,000,000, unit price >= 0.00).
   * Each line is checked on its own; a bad line is skipped instead of dropping every line. Null if not an array.
   */
  function parseReceiptItems(raw) {
    if (!Array.isArray(raw)) return null;
    var out = [];
    for (var i = 0; i < raw.length && i < 100; i++) {
      var it = raw[i];
      if (!it || typeof it !== "object" || Array.isArray(it)) continue;
      if (typeof it.name !== "string" || !it.name.trim() || /[\u0000-\u001f\u007f]/.test(it.name)) continue;
      if (typeof it.quantity !== "number" || Math.floor(it.quantity) !== it.quantity || it.quantity < 1 || it.quantity > 1000000) continue;
      var u = typeof it.unit_usd === "number" && isFinite(it.unit_usd) ? String(it.unit_usd) : it.unit_usd;
      if (typeof u !== "string") continue;
      var m = /^(0|[1-9][0-9]{0,6})(?:\.([0-9]{1,2}))?$/.exec(u);
      if (!m) continue;
      var frac = (m[2] || "");
      while (frac.length < 2) frac += "0";
      var line = { name: it.name.trim().slice(0, 200), quantity: it.quantity, unit_usd: m[1] + "." + frac };
      if (skuOf(it.sku)) line.sku = it.sku;
      out.push(line);
    }
    return { items: out };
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
    var frac = s.slice(s.length - 8);
    return whole + "." + frac + " KAS";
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

  /** Saves JSON as a file via a Blob URL (no HTML involved). */
  function downloadJson(value, name, verbatim) {
    try {
      var blob = new Blob([(verbatim ? verbatimJson(value) : prettySorted(value)) + "\n"], { type: "application/json" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = String(name).replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 120);
      a.rel = "noopener";
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    } catch (e) { /* ignore */ }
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
  /** The official Kaspa coin brand mark: Kaspa-green coin, K knocked out over a white disc (built with createElementNS). */
  function svgMark(size) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", KASPA_COIN_VIEWBOX);
    svg.setAttribute("width", String(size));
    svg.setAttribute("height", String(size));
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    svg.setAttribute("data-kaspa-coin-mark", "");
    var disc = document.createElementNS(ns, "circle");
    disc.setAttribute("cx", "98.52");
    disc.setAttribute("cy", "98.43");
    disc.setAttribute("r", "41.03");
    disc.setAttribute("fill", "#FFFFFF");
    var coin = document.createElementNS(ns, "path");
    coin.setAttribute("d", KASPA_COIN_PATH);
    coin.setAttribute("fill", KASPA_GREEN);
    svg.appendChild(disc);
    svg.appendChild(coin);
    return svg;
  }

  /** The official KasGate mark: two bracket halves forming a tall hexagon around four linked cubes (same geometry as the site logo), built with createElementNS. */
  var KASGATE_MARK_VIEWBOX = "120 70 162 252";
  function kasgateMark(height) {
    var ns = "http://www.w3.org/2000/svg";
    function node(tag, attrs, kids) {
      var n = document.createElementNS(ns, tag);
      for (var k in attrs) if (hasOwn(attrs, k)) n.setAttribute(k, attrs[k]);
      if (kids) for (var i = 0; i < kids.length; i++) n.appendChild(kids[i]);
      return n;
    }
    var svg = node("svg", {
      viewBox: KASGATE_MARK_VIEWBOX,
      width: String(Math.round(height * 162 / 252 * 100) / 100),
      height: String(height),
      "aria-hidden": "true",
      focusable: "false",
      "data-kasgate-mark": ""
    });
    svg.appendChild(node("g", { fill: "#47c2a3" }, [
      node("polygon", { points: "179,77 179,90 139,113 139,278 179,301 179,314 128,284 128,107" }),
      node("polygon", { points: "223,77 223,90 263,113 263,278 223,301 223,314 274,284 274,107" })
    ]));
    svg.appendChild(node("g", { stroke: "#8ff0d6", "stroke-width": "3", "stroke-linecap": "round" }, [
      node("line", { x1: "201", y1: "182", x2: "168", y2: "203" }),
      node("line", { x1: "201", y1: "182", x2: "234", y2: "203" }),
      node("line", { x1: "168", y1: "203", x2: "201", y2: "223" }),
      node("line", { x1: "234", y1: "203", x2: "201", y2: "223" })
    ]));
    var faces = [
      ["188.5,174.75 201,182 201,196.5 188.5,189.25", "#3fb596"],
      ["201,182 213.5,174.75 213.5,189.25 201,196.5", "#2b8670"],
      ["201,167.5 213.5,174.75 201,182 188.5,174.75", "#66dcc0"],
      ["155.5,195.75 168,203 168,217.5 155.5,210.25", "#3fb596"],
      ["168,203 180.5,195.75 180.5,210.25 168,217.5", "#2b8670"],
      ["168,188.5 180.5,195.75 168,203 155.5,195.75", "#66dcc0"],
      ["221.5,195.75 234,203 234,217.5 221.5,210.25", "#3fb596"],
      ["234,203 246.5,195.75 246.5,210.25 234,217.5", "#2b8670"],
      ["234,188.5 246.5,195.75 234,203 221.5,195.75", "#66dcc0"],
      ["188.5,215.75 201,223 201,237.5 188.5,230.25", "#3fb596"],
      ["201,223 213.5,215.75 213.5,230.25 201,237.5", "#2b8670"],
      ["201,208.5 213.5,215.75 201,223 188.5,215.75", "#66dcc0"]
    ];
    var cubes = node("g", { stroke: "#03121a", "stroke-width": "1.1", "stroke-linejoin": "round" });
    for (var f = 0; f < faces.length; f++) cubes.appendChild(node("polygon", { points: faces[f][0], fill: faces[f][1] }));
    svg.appendChild(cubes);
    return svg;
  }
  /** Subtle "Powered by KasGate" lockup with the official mark (modal footer and confirmed / settled views). */
  function kasgateLockup(cls) {
    return h("div", { className: "kg-lockup" + (cls ? " " + cls : ""), "data-kasgate-brand-lockup": "" }, [kasgateMark(16), h("span", { text: "Powered by KasGate" })]);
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
  function resolveLegalBase() {
    var explicit = attr("data-legal-base");
    var src = ownScript && ownScript.src ? ownScript.src : "";
    var raw = explicit || src;
    if (raw) {
      try {
        var u = new URL(raw, window.location ? window.location.href : undefined);
        if (u.protocol === "https:" || u.protocol === "http:") return u.origin;
      } catch (e) {
        /* fall through to the default legal origin */
      }
    }
    return LEGAL_ORIGIN;
  }
  function resolveWebOrigin() {
    var src = ownScript && ownScript.src ? ownScript.src : "";
    if (src) {
      try {
        var u = new URL(src, window.location ? window.location.href : undefined);
        if (u.protocol === "https:" || u.protocol === "http:") return u.origin;
      } catch (e) { /* fall through */ }
    }
    return LEGAL_ORIGIN;
  }
  function validateFiatAmount(raw) {
    if (typeof raw !== "string" && typeof raw !== "number") return null;
    var text = typeof raw === "number" ? (isFinite(raw) ? String(raw) : "") : raw.trim();
    if (!text || !FIAT_REDIRECT_AMOUNT_RE.test(text)) return null;
    var n = Number(text);
    if (!isFinite(n) || n < 1 || n > 25000) return null;
    return text;
  }
  function buildBuyKasHref(amountUsd) {
    var valid = validateFiatAmount(amountUsd);
    var base = resolveWebOrigin() + "/go/buy-kas";
    return valid ? base + "?amount=" + encodeURIComponent(valid) : base;
  }
  function isMobileInAppWebView(ua) {
    var s = typeof ua === "string" ? ua : (typeof navigator !== "undefined" && navigator.userAgent ? navigator.userAgent : "");
    return IN_APP_WEBVIEW_RE.test(s);
  }
  function openExternalSafely(href, event) {
    if (event && typeof event.preventDefault === "function") event.preventDefault();
    if (!href) return;
    if (isMobileInAppWebView()) {
      if (window.location && typeof window.location.assign === "function") window.location.assign(href);
      return;
    }
    var popup = null;
    try { popup = window.open(href, "_blank"); } catch (e) { popup = null; }
    if (popup) {
      try { popup.opener = null; } catch (e) { /* ignore */ }
      return;
    }
    if (window.location && typeof window.location.assign === "function") window.location.assign(href);
  }
  function atomicQrRefusalError() {
    var err = new Error("Single output QR codes are disabled for atomic two output stablecoin checkouts. Both outputs must be sent in ONE Kaspa transaction.");
    err.code = "atomic_two_output_single_qr_refused";
    return err;
  }
  function buildPlainQrAddress(addr, outputCount) {
    if (outputCount !== undefined && outputCount !== null && Number(outputCount) > 1) throw atomicQrRefusalError();
    if (typeof addr !== "string") throw new Error("Invalid Kaspa address");
    var clean = addr.trim().toLowerCase();
    if (!clean || DOUBLE_PREFIX_RE.test(clean)) throw new Error("Invalid Kaspa address");
    if (clean.indexOf(KASPA_HRP + ":") !== 0 || !validateAddress("kas:kaspa", clean)) throw new Error("Invalid Kaspa address for active network");
    return clean;
  }
  function buildSingleOutputUri(addr, sompi, outputCount) {
    var clean = buildPlainQrAddress(addr, outputCount);
    var amt = typeof sompi === "bigint" ? sompi : sompiOf(sompi);
    if (amt === null || amt <= BigInt(0)) throw new Error("Invalid Kaspa amount");
    return clean + "?amount=" + sompiToKas(amt);
  }
  var config = {
    legalBase: resolveLegalBase(),
    merchant: clip(attr("data-merchant") || (document.title || "Merchant"), 80) || "Merchant",
    currency: normCurrency(attr("data-currency")),
    settlement: isOfferedRail(railNorm(attr("data-settlement"))) ? railNorm(attr("data-settlement")) : isKusdtSettlement(attr("data-settlement")) ? "kusdt:kaspa" : "usdc:base",
    settlementComingSoon: isComingSoonSettlement(attr("data-settlement")) || (!KUSDT_ENABLED && isKusdtSettlement(attr("data-settlement"))),
    address: (attr("data-address") || "").trim(),
    merchantId: "",
    demo: attr("data-demo") === "true",
    mode: IS_MAINNET ? "mainnet" : "testnet",
    apiBase: resolveApiBase(),
    stablecoinEndpoint: "",
    payouts: { "base:usdc": "", "base:usdt": "", "bnb:usdt": "", "solana:usdt": "", "tron:usdt": "" }
  };
  /**
   * Stablecoin settlement endpoint. The gateway's /v1/pay/stablecoin/* routes are merchant-authenticated, so the browser
   * talks to a merchant-side proxy: data-stablecoin-endpoint (your server, forwarding with your kg_ API key), else this
   * site's /api/pay/stablecoin (which uses the signed-in KasGate merchant session, same origin only).
   */
  function resolveStablecoinEndpoint() {
    var explicit = attr("data-stablecoin-endpoint");
    if (explicit) {
      try {
        var u = new URL(explicit, window.location ? window.location.href : undefined);
        if (u.protocol === "https:" || u.protocol === "http:") return u.origin + u.pathname.replace(/\/+$/, "");
      } catch (e) { /* fall through */ }
      return "";
    }
    return config.apiBase ? config.apiBase + "/api/pay/stablecoin" : "";
  }
  config.stablecoinEndpoint = resolveStablecoinEndpoint();
  config.stablecoinExplicit = !!attr("data-stablecoin-endpoint");
  /**
   * The default endpoint ({apiBase}/api/pay/stablecoin) authenticates with the KasGate merchant session cookie, so it only
   * works when this page IS that origin. On a merchant's own site (cross-origin) stablecoin rails need data-stablecoin-endpoint.
   */
  function stableEndpointConnected() {
    if (!config.stablecoinEndpoint) return false;
    if (config.stablecoinExplicit) return true;
    try { return !!window.location && new URL(config.stablecoinEndpoint, window.location.href).origin === window.location.origin; } catch (e) { return false; }
  }
  var NO_STABLE_ENDPOINT = "This merchant hasn't connected stablecoin settlement. Pay with Direct KAS.";
  config.payouts["base:usdc"] = (attr("data-usdc-base-address") || "").trim();
  config.payouts["base:usdt"] = (attr("data-usdt-base-address") || "").trim();
  config.payouts["bnb:usdt"] = (attr("data-usdt-bnb-address") || "").trim();
  config.payouts["solana:usdt"] = (attr("data-usdt-solana-address") || "").trim();
  config.payouts["tron:usdt"] = (attr("data-usdt-trc20-address") || "").trim();
  config.merchantId = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(attr("data-merchant-id") || "") ? attr("data-merchant-id") : merchantIdFrom(config.merchant);
  // Page-wide order metadata from the script tag; per-element data-* attributes take precedence (validated per checkout).
  config.orderId = attr("data-order-id") || "";
  config.invoiceId = attr("data-invoice-id") || "";
  config.sku = attr("data-sku") || "";
  config.items = attr("data-items") || "";
  if (attr("data-mode") && attr("data-mode") !== config.mode && window.console) {
    window.console.warn(IS_MAINNET ? "[KasGate Pay] This checkout runs on Kaspa mainnet (live payments only); data-mode is ignored." : "[KasGate Pay] Only data-mode=\"testnet\" (Kaspa testnet-10) is supported; running in testnet mode.");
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
    ".addr{display:flex;align-items:center;gap:8px;margin-top:6px;min-width:0}.addr .mono{flex:1;min-width:0;background:#f2f2f7;border-radius:8px;padding:8px}.addr .ph{word-break:normal;overflow-wrap:break-word}" +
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
    ".foot{margin-top:12px;font-size:11px;color:#8e8e93;text-align:center}" +
    ".kg-lockup{display:flex;align-items:center;justify-content:center;gap:6px;font-size:11px;font-weight:600;letter-spacing:.01em;color:#6c6c70}.kg-lockup svg{display:block;flex:none}" +
    ".foot .kg-lockup{margin-bottom:6px}.krecv .kg-lockup{margin-top:14px;padding-top:10px;border-top:1px solid #ececf0}" +
    ".brand svg[data-kasgate-mark]{display:block;flex:none}" +
    ".kw{color:#6c6c70;flex:1 1 auto;min-width:0;overflow-wrap:anywhere}.vw{text-align:right;flex:0 1 auto;min-width:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}" +
    ".cd{font:700 20px/1.1 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.04em}.sbx{background:#ede9fe;color:#5b21b6;margin-left:6px}" +
    ".acts{display:flex;flex-wrap:wrap;gap:2px;justify-content:flex-end}" +
    ".seg{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}" +
    ".seg button{all:unset;box-sizing:border-box;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;min-height:56px;min-width:0;padding:8px 4px;border-radius:10px;border:1.5px solid #d1d1d6;background:#fff;color:#1c1c1e;cursor:pointer;text-align:center}" +
    ".seg button:focus-visible{outline:3px solid #0a84ff;outline-offset:2px}" +
    ".seg button[aria-checked=true]{border-color:#000;background:#000;color:#fff}" +
    ".seg button[disabled]{opacity:.45;cursor:default}" +
    ".seg{grid-template-columns:repeat(2,minmax(0,1fr))}" +
    ".segt{font-size:13px;font-weight:700;line-height:1.15;overflow-wrap:anywhere}.segs{font-size:10.5px;opacity:.75;line-height:1.2;overflow-wrap:anywhere}" +
    ".segs.soon{font-weight:700;opacity:1;text-transform:uppercase;letter-spacing:.03em}" +
    ".seg button[data-kasgate-rail-status=coming_soon]{border-style:dashed;background:#f5f5f7;cursor:not-allowed}" +
    ".caps{background:#fff4d6;color:#6b4500;border-radius:10px;padding:8px 10px;font-size:12px;font-weight:600;line-height:1.35}" +
    ".help{font-size:12px;color:#6c6c70;line-height:1.4}" +
    "input[aria-invalid=true]{border-color:#c81e1e}" +
    ".out{border:1px solid #ececf0;border-radius:10px;padding:8px 10px;margin-top:8px;min-width:0}.out .row{border-bottom:0;padding:2px 0}" +
    ".tot{font-weight:700;font-size:16px}" +
    ".banner{border-radius:10px;padding:10px 12px;margin-top:10px;font-size:13px;line-height:1.4}.banner strong{display:block;font-size:14px;margin-bottom:2px}" +
    ".banner.neutral{background:#f2f2f7;color:#3a3a3c}.banner.progress{background:#e8f1ff;color:#0b4fa8}.banner.hold{background:#fff4d6;color:#7a4b00;border:1px solid #f0c25b}" +
    ".banner.success{background:#e5f7ea;color:#1f6a35}.banner.warning{background:#fff1e6;color:#8a3d00}.banner.danger{background:#fde8e8;color:#9b1c1c}" +
    ".step.fail .dot{border-color:#c81e1e;color:#c81e1e}" +
    ".hash{padding:8px 0;border-bottom:1px solid #ececf0;min-width:0}.hash:last-child{border-bottom:0}" +
    ".hash .hk{display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:13px;color:#6c6c70}" +
    ".qr{display:flex;justify-content:center;margin:10px 0 2px}.qr svg{width:184px;height:184px;max-width:100%;border-radius:8px;background:#fff;border:1px solid #ececf0}" +
    ".fl{border-bottom:1px solid #ececf0;padding:4px 0 6px;min-width:0}.fl:last-child{border-bottom:0}.fl .row{border-bottom:0;padding:2px 0}.fl .sub{margin-top:0;font-size:12px}" +
    ".consent{font-size:12px;color:#6c6c70;margin-top:10px;text-align:center;line-height:1.4}.consent a{color:#0a84ff;text-decoration:underline}" +
    "a.btn{text-decoration:none}" +
    ".krecv{text-align:center;padding:18px 14px}.krecv-ic{width:48px;height:48px;border-radius:50%;background:#e5f7ea;color:#1f6a35;display:flex;align-items:center;justify-content:center;margin:0 auto 10px;font-size:26px;font-weight:700}" +
    ".krecv-ic.warn{background:#fff1e6;color:#8a3d00}.krecv-ic.bad{background:#fde8e8;color:#9b1c1c}" +
    ".krecv-h{display:block;font-size:19px;line-height:1.3;margin:0 0 6px;overflow-wrap:anywhere}.krecv-sub{font-size:13.5px;line-height:1.45;color:#3a3a3c;margin:0;overflow-wrap:anywhere}" +
    ".krecv-pill{display:inline-flex;align-items:center;gap:7px;margin-top:12px;padding:6px 12px;border-radius:999px;background:#e8f1ff;color:#0b4fa8;font-size:12.5px;font-weight:600;max-width:100%}" +
    ".krecv-pill.ok{background:#e5f7ea;color:#1f6a35}.krecv-pill.warn{background:#fff1e6;color:#8a3d00}.krecv-pill.bad{background:#fde8e8;color:#9b1c1c}.krecv-pill.hold{background:#fff4d6;color:#7a4b00}" +
    ".krecv-spin{width:10px;height:10px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;animation:kgpspin 0.9s linear infinite;flex:none}@keyframes kgpspin{to{transform:rotate(360deg)}}@media (prefers-reduced-motion:reduce){.krecv-spin{animation:none}}" +
    ".krecv-links{display:flex;flex-direction:column;gap:6px;margin-top:12px;font-size:13px}.krecv-links a{color:#0a84ff;text-decoration:underline;overflow-wrap:anywhere}.krecv-links .mono{font-size:11.5px;color:#6c6c70;overflow-wrap:anywhere}" +
    ".amt-act{display:inline-flex;align-items:center;gap:6px;flex-shrink:0}" +
    "details.fallback{width:100%}details.fallback summary{cursor:pointer;font-size:13px;font-weight:600;color:#6c6c70;list-style:none;display:flex;align-items:center;justify-content:space-between;padding:2px 0;user-select:none}" +
    "details.fallback summary::-webkit-details-marker{display:none}" +
    "details.fallback summary::after{content:'+';font-size:16px;font-weight:500;color:#8e8e93}details.fallback[open] summary::after{content:'−'}" +
    "details.fallback .fb-body{margin-top:10px}" +
    ".hero-top{display:flex;align-items:center;justify-content:space-between;gap:8px;min-width:0}" +
    ".hero-merch{font-size:13px;font-weight:600;color:#6c6c70;min-width:0;overflow-wrap:anywhere}" +
    ".hero-cd{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;background:#f2f2f7;color:#1c1c1e;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;font-weight:600;flex:none}" +
    ".hero-total{font-size:32px;font-weight:700;letter-spacing:-.02em;line-height:1.15;margin-top:4px;color:#1c1c1e}" +
    ".hero-kas{font-size:15px;font-weight:600;color:#3a3a3c;margin-top:4px;overflow-wrap:anywhere}" +
    ".qr-toggle{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:10px 0 8px}" +
    ".qr-toggle button{all:unset;box-sizing:border-box;display:flex;align-items:center;justify-content:center;min-height:36px;padding:6px 10px;border-radius:8px;border:1px solid #d1d1d6;background:#f2f2f7;color:#3a3a3c;font-size:12.5px;font-weight:600;cursor:pointer;text-align:center}" +
    ".qr-toggle button[aria-pressed=\"true\"]{background:#1c1c1e;border-color:#1c1c1e;color:#fff}" +
    ".qr-toggle button:focus-visible,.coll-btn:focus-visible{outline:3px solid #0a84ff;outline-offset:2px}" +
    ".coll-btn{all:unset;box-sizing:border-box;display:flex;align-items:center;justify-content:space-between;gap:8px;width:100%;min-height:40px;padding:6px 2px;font-size:14px;font-weight:600;color:#1c1c1e;cursor:pointer}" +
    ".coll-btn::after{content:'+';font-size:17px;font-weight:500;color:#6c6c70;flex:none}" +
    ".coll-btn[aria-expanded=\"true\"]::after{content:'−'}" +
    ".coll-body{margin-top:8px;min-width:0}" +
    ".wallet-hint{margin-top:8px;padding:10px 12px;border-radius:10px;background:#fff4d6;color:#7a4b00;font-size:12.5px;line-height:1.45;overflow-wrap:anywhere}" +
    ".exchange-pay{margin-top:10px;padding:12px;border:1px solid rgba(16,185,129,.4);border-radius:8px;background:#09090b;color:#e4e4e7;text-align:left;min-width:0;overflow-wrap:anywhere}.exchange-pay-label{display:flex;align-items:center;gap:6px;margin:0 0 6px;color:#6ee7b7;font-size:14px;font-weight:600}.exchange-pay ol{list-style:decimal;margin:10px 0 0;padding-left:20px;font-size:12px;line-height:1.625}.exchange-pay li{margin:4px 0}.exchange-pay .row{flex-wrap:wrap;align-items:center;border-bottom-color:#27272a;color:#e4e4e7}.exchange-pay .row *{color:inherit}.exchange-pay .amt-act{flex-wrap:wrap;flex-shrink:1;min-width:0}.exchange-pay button{background:#18181b;border-color:#3f3f46}" +
    ".buy-steps{margin:8px 0 10px;padding-left:18px;font-size:13px;line-height:1.45;color:#3a3a3c}.buy-steps li{margin:4px 0}" +
    ".copy-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}" +
    "@media (max-width:360px){.copy-grid{grid-template-columns:1fr}}";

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

  /** Order metadata of a price element: its own data-* attributes, else its [data-kasgate-item] holder's (re-read on click). */
  function orderMeta(el) {
    var holder = el.closest ? el.closest("[data-kasgate-item],[data-order-id],[data-invoice-id],[data-items],[data-sku]") : null;
    function pick(name) {
      var v = el.getAttribute(name);
      if ((v === null || v === "") && holder && holder.getAttribute) v = holder.getAttribute(name);
      return v === null || v === "" ? undefined : v;
    }
    return { orderId: pick("data-order-id"), invoiceId: pick("data-invoice-id"), sku: pick("data-sku"), items: pick("data-items") };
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
            var meta = orderMeta(target);
            try {
              openCheckout({ amount: now.amount, item: n, orderId: meta.orderId, invoiceId: meta.invoiceId, sku: meta.sku, items: meta.items });
              target.removeAttribute("data-kasgate-pay-rejected");
            } catch (err) {
              target.setAttribute("data-kasgate-pay-rejected", "");
              if (window.console) window.console.warn("[KasGate Pay] " + clip(err && err.message ? String(err.message) : "Checkout was not opened.", 200));
            }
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
    if (!isSession(s) || s.deposit_address.indexOf(KASPA_HRP + ":") !== 0) return false;
    if (s.network !== undefined && s.network !== NETWORK) return false;
    if (!expected) return true;
    if (expected.sessionId && s.session_id !== expected.sessionId) return false;
    // Echoed order references must match what this page sent (fail closed).
    if (expected.orderId && s.order_id !== undefined && s.order_id !== null && s.order_id !== expected.orderId) return false;
    if (expected.invoiceId && s.invoice_id !== undefined && s.invoice_id !== null && s.invoice_id !== expected.invoiceId) return false;
    var expCcy = normCurrency(expected.currency);
    if (expCcy !== "USD" && typeof s.fiat_currency === "string" && s.fiat_currency.trim().toUpperCase() === expCcy && s.fiat_amount !== undefined && s.fiat_amount !== null) {
      var gotFiat = parseFiatPrice(s.fiat_amount, expCcy);
      var wantFiat = parseFiatPrice(expected.amount, expCcy);
      if (!gotFiat || !wantFiat || Math.abs(gotFiat.cents - wantFiat.cents) > 0.5) return false;
    } else if (expCcy === "USD") {
      var got = parsePrice(typeof s.amount_usd === "number" ? String(s.amount_usd) : s.amount_usd);
      var want = parsePrice(expected.amount);
      if (!got || !want || Math.abs(got.cents - want.cents) > 0.5) return false;
    }
    if (expected.settlement === "kusdt:kaspa" && KUSDT_ENABLED) {
      if (s.settlement_asset !== undefined || s.settlement_chain !== undefined) {
        var kusdtPair = String(s.settlement_asset).trim().toLowerCase() + ":" + String(s.settlement_chain).trim().toLowerCase();
        if (kusdtPair !== "kusdt:kaspa" && kusdtPair !== "kaspa:kusdt") return false;
      }
      return sameAddress("kaspatest", s.settlement_address, String(expected.address || "").trim());
    }
    if (!isRail(expected.settlement)) return false;
    if (s.settlement_asset !== undefined || s.settlement_chain !== undefined) {
      if (String(s.settlement_asset).toLowerCase() + ":" + String(s.settlement_chain) !== expected.settlement) return false;
    }
    return sameAddress(RAILS[expected.settlement].format, s.settlement_address, String(expected.address || "").trim());
  }
  /**
   * Both error shapes: {error: message, code} (KasGate Next.js proxy) and {error: code, message} (raw gateway).
   * A machine code is never shown to the buyer: known codes map to copy, anything else falls back to the message.
   */
  var CODE_LIKE = /^[a-z][a-z0-9_]{2,63}$/;
  function errorInfo(d) {
    if (!d || typeof d !== "object") return { code: "", message: "" };
    var err = typeof d.error === "string" ? d.error : "";
    var msg = typeof d.message === "string" ? d.message : "";
    if (typeof d.code === "string" && CODE_LIKE.test(d.code)) return { code: d.code, message: err && !CODE_LIKE.test(err) ? err : msg };
    if (err && CODE_LIKE.test(err)) return { code: err, message: msg };
    return { code: "", message: err || msg };
  }
  var STABLE_ERRORS = {
    stablecoin_settlement_disabled: "Stablecoin settlement is not enabled on this gateway.",
    swap_cap_exceeded: "This checkout would exceed a stablecoin limit. Pay with Direct KAS or try a smaller amount.",
    invalid_amount: "The amount was rejected. Enter a positive USD amount such as 49.99.",
    invalid_refund_address: "The refund address was rejected. Use a " + KASPA_HRP + ": address you own.",
    invalid_payout_address: "The merchant payout address was rejected for this rail.",
    unsupported_rail: "This rail is not supported.",
    swap_error: "The swap provider reported an error. Try again shortly or pay with Direct KAS.",
    swap_quote_failed: "The swap provider could not quote this amount. Try again shortly.",
    swap_spread_exceeded: "The swap provider's rate is too far from the oracle rate right now. Try again shortly.",
    swap_oracle_unavailable: "The KAS/USD oracle is unavailable. Try again shortly.",
    swap_liquidity_bounds: "This amount is outside the swap provider's limits.",
    swap_circuit_open: "Swap providers are temporarily paused. Try again shortly or pay with Direct KAS.",
    swap_provider_unavailable: "No swap provider is available right now. Try again shortly or pay with Direct KAS.",
    order_not_found: "No such KasGate Pay order for this merchant.",
    order_not_pending: "Only a pending, non-sandbox Pay order can settle in stablecoins.",
    settlement_exists: "This Pay order already has a stablecoin settlement.",
    settlement_not_found: "No such stablecoin settlement.",
    settlement_already_paid: "This settlement is already bound to another transaction.",
    settlement_closed: "This settlement is closed.",
    settlement_expired: "This settlement expired.",
    quote_expired: "The fixed-rate quote expired before the payment arrived. Start a new checkout.",
    txid_already_used: "This transaction id was already used for another payment.",
    order_already_settled: "This order was already settled another way.",
    payment_not_found: "That transaction was not found on " + NET_NAME + " yet. Check the txid, wait for it to confirm, and try again.",
    invalid_payment: "That transaction does not pay both outputs exactly as quoted, so it was not accepted.",
    invalid_fee_split: "That transaction does not pay both outputs exactly as quoted, so it was not accepted.",
    invalid_payout: "That transaction does not pay the quoted outputs, so it was not accepted.",
    invalid_payment_header: "That transaction could not be verified.",
    rpc_unavailable: "The Kaspa node is unavailable right now. Try again shortly.",
    service_unavailable: "The payment ledger is unavailable right now. Try again shortly."
  };
  function errorText(res, fallback) {
    var info = errorInfo(res && res.data);
    if (info.code && hasOwn(STABLE_ERRORS, info.code)) return STABLE_ERRORS[info.code];
    return clip(info.message && !CODE_LIKE.test(info.message) ? info.message : fallback, 200);
  }

  // ---- stablecoin checkout helpers (Wave 4C) -----------------------------------------------------------------
  function stableApi(path, method, body) {
    var base = config.stablecoinEndpoint;
    if (!base || typeof fetch !== "function" || !stableEndpointConnected()) return Promise.reject(new Error("no stablecoin endpoint"));
    var same = false;
    try { same = !!window.location && new URL(base, window.location.href).origin === window.location.origin; } catch (e) { same = false; }
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, 10000) : null;
    // The merchant session cookie is only ever sent to this page's own origin.
    var init = { method: method || "GET", headers: { Accept: "application/json" }, credentials: same ? "same-origin" : "omit", cache: "no-store", redirect: "error" };
    if (ctrl) init.signal = ctrl.signal;
    if (body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
    return fetch(base + path, init).then(function (res) {
      if (timer) clearTimeout(timer);
      return res.text().then(function (text) {
        var data = null;
        try { data = text && text.length <= 262144 ? JSON.parse(text) : null; } catch (e) { data = null; }
        return { ok: res.ok, status: res.status, data: data };
      });
    }, function (err) { if (timer) clearTimeout(timer); throw err; });
  }
  function sompiOf(v) {
    if (typeof BigInt !== "function") return null;
    if (typeof v === "number" && isFinite(v) && Math.floor(v) === v && v >= 0 && v <= 9007199254740991) return BigInt(v);
    if (typeof v === "string" && /^(0|[1-9][0-9]{0,18})$/.test(v)) return BigInt(v);
    return null;
  }
  /** Output 2: max(ceil(X * bps / 10000), min) (app.swap.types.protocol_fee_sompi). */
  function stableFee(x, bps, min) {
    if (Number(bps) === 0) return BigInt(0); // launch tier: no Output 2
    var pct = (x * BigInt(bps) + BigInt(9999)) / BigInt(10000);
    return pct >= min ? pct : BigInt(0); // waived below the minimum: no Output 2
  }
  function kasTestAddr(a) { return typeof a === "string" && validateAddress("kas:kaspa", a.toLowerCase()); }
  /** Buyer-owned refund address: a checksummed kaspatest: address, never the treasury or the swap deposit address. */
  function checkRefundAddress(v, treasury, deposit) {
    if (typeof v !== "string" || !v.trim()) return { ok: false, error: "Enter your own " + NET_NAME + " refund address." };
    var a = v.trim().toLowerCase();
    if (!IS_MAINNET && a.indexOf("kaspa:") === 0) return { ok: false, error: "Mainnet addresses are not accepted: this checkout runs on Kaspa testnet-10 (kaspatest:\u2026)." };
    if (IS_MAINNET && a.indexOf("kaspatest:") === 0) return { ok: false, error: "Testnet addresses are not accepted: this checkout runs on Kaspa mainnet (kaspa:\u2026)." };
    if (!kasTestAddr(a)) return { ok: false, error: "Enter a valid " + KASPA_HRP + ": address (checksum verified)." };
    if (typeof treasury === "string" && a === treasury.toLowerCase()) return { ok: false, error: "The refund address must be buyer-owned, never the KasGate treasury." };
    if (typeof deposit === "string" && a === deposit.toLowerCase()) return { ok: false, error: "The refund address must be buyer-owned, never the swap deposit address." };
    return { ok: true, value: a };
  }
  // Keccak-256 (original padding 0x01, as Ethereum uses; NOT NIST SHA3) for EIP-55, mirroring app/pay_addresses.py.
  var K_RC = ["0x0000000000000001", "0x0000000000008082", "0x800000000000808A", "0x8000000080008000", "0x000000000000808B", "0x0000000080000001",
    "0x8000000080008081", "0x8000000000008009", "0x000000000000008A", "0x0000000000000088", "0x0000000080008009", "0x000000008000000A",
    "0x000000008000808B", "0x800000000000008B", "0x8000000000008089", "0x8000000000008003", "0x8000000000008002", "0x8000000000000080",
    "0x000000000000800A", "0x800000008000000A", "0x8000000080008081", "0x8000000000008080", "0x0000000080000001", "0x8000000080008008"];
  var K_ROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]];
  function keccak256Hex(text) {
    var M = (BigInt(1) << BigInt(64)) - BigInt(1);
    function rotl(v, n) { if (!n) return v; var b = BigInt(n); return ((v << b) | (v >> (BigInt(64) - b))) & M; }
    var rate = 136, bytes = [], i, x, y, r;
    for (i = 0; i < text.length && i < rate - 1; i++) bytes.push(text.charCodeAt(i) & 255);
    bytes.push(1);
    while (bytes.length < rate) bytes.push(0);
    bytes[rate - 1] |= 128;
    var state = [];
    for (i = 0; i < 25; i++) state.push(BigInt(0));
    for (i = 0; i < rate / 8; i++) { var lane = BigInt(0); for (var k = 7; k >= 0; k--) lane = (lane << BigInt(8)) | BigInt(bytes[8 * i + k]); state[i] = lane; }
    for (r = 0; r < 24; r++) {
      var c = [];
      for (x = 0; x < 5; x++) c.push(state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20]);
      for (x = 0; x < 5; x++) { var d = c[(x + 4) % 5] ^ rotl(c[(x + 1) % 5], 1); for (y = 0; y < 5; y++) state[x + 5 * y] ^= d; }
      var moved = new Array(25);
      for (x = 0; x < 5; x++) for (y = 0; y < 5; y++) moved[y + 5 * ((2 * x + 3 * y) % 5)] = rotl(state[x + 5 * y], K_ROT[x][y]);
      for (y = 0; y < 5; y++) for (x = 0; x < 5; x++) state[x + 5 * y] = moved[x + 5 * y] ^ ((~moved[(x + 1) % 5 + 5 * y] & M) & moved[(x + 2) % 5 + 5 * y]);
      state[0] ^= BigInt(K_RC[r]);
    }
    var out = "";
    for (i = 0; i < 4; i++) for (var j = 0; j < 8; j++) { var byte = Number((state[i] >> BigInt(8 * j)) & BigInt(255)); out += (byte < 16 ? "0" : "") + byte.toString(16); }
    return out;
  }
  /** EIP-55: all-lowercase or all-uppercase is accepted; a mixed-case address must match its Keccak-256 checksum. */
  function eip55Ok(a) {
    var body = a.slice(2);
    var letters = body.replace(/[^a-fA-F]/g, "");
    if (letters === letters.toLowerCase() || letters === letters.toUpperCase()) return true;
    if (typeof BigInt !== "function") return false;
    var digest = keccak256Hex(body.toLowerCase());
    for (var i = 0; i < 40; i++) {
      var ch = body.charAt(i);
      if (/[a-f]/i.test(ch) && ((parseInt(digest.charAt(i), 16) >= 8) !== (ch === ch.toUpperCase()))) return false;
    }
    return true;
  }
  function stablePayoutOk(railId, a) {
    if (typeof a !== "string" || !hasOwn(STABLE_RAILS, railId) || !STABLE_RAILS[railId].stable) return false;
    if (railId === "base:usdc") return /^0x[0-9a-fA-F]{40}$/.test(a) && !/^0x0{40}$/i.test(a) && eip55Ok(a);
    return validateAddress("usdt:trc20", a);
  }
  var DEC_RE = /^(0|[1-9][0-9]{0,12})(\.[0-9]{1,18})?$/;
  function checkStableConfig(d) {
    if (!d || typeof d !== "object" || typeof d.enabled !== "boolean" || !Array.isArray(d.rails)) return null;
    if (typeof d.platform_fee_bps !== "number" || sompiOf(d.platform_fee_min_sompi) === null) return null;
    if (!DEC_RE.test(String(d.beta_max_checkout_usd)) || !DEC_RE.test(String(d.beta_daily_merchant_cap_usd)) || !DEC_RE.test(String(d.beta_daily_global_cap_usd))) return null;
    return {
      enabled: d.enabled, network: d.network, mode: d.provider_mode === "live" ? "live" : "mock", rails: d.rails.slice(0, 4),
      feeBps: d.platform_fee_bps, feeMin: String(sompiOf(d.platform_fee_min_sompi)),
      caps: { checkout: String(d.beta_max_checkout_usd), merchant: String(d.beta_daily_merchant_cap_usd), global: String(d.beta_daily_global_cap_usd) }
    };
  }
  /** USD decimal string -> micro-dollars (BigInt) so "49.99" and "49.990000" compare equal; null when malformed. */
  function usdMicros(v) {
    if (typeof BigInt !== "function") return null;
    var m = /^(0|[1-9][0-9]{0,8})(?:\.([0-9]{1,6}))?$/.exec(typeof v === "string" ? v.trim() : typeof v === "number" ? String(v) : "");
    return m ? BigInt(m[1]) * BigInt(1000000) + BigInt(((m[2] || "") + "000000").slice(0, 6)) : null;
  }
  /** The merchant_payout_usd a quote or settlement reports must equal this checkout's price. */
  function usdMatches(reported, expected) {
    var a = usdMicros(reported), b = usdMicros(expected);
    return a !== null && b !== null && a === b;
  }
  function checkStableQuote(d, railId, usd) {
    if (!d || typeof d !== "object" || d.rail !== railId || (d.fee_bearer !== undefined && d.fee_bearer !== "buyer")) return null;
    if (usd !== undefined && !usdMatches(d.merchant_payout_usd, usd)) return null;
    var x = sompiOf(d.swap_input_sompi), f = sompiOf(d.protocol_fee_sompi), t = sompiOf(d.total_buyer_sompi);
    if (x === null || f === null || t === null || x <= BigInt(0) || x + f !== t) return null;
    if (!kasTestAddr(d.treasury_address) || typeof d.valid_until !== "string" || !isFinite(Date.parse(d.valid_until))) return null;
    var spread = typeof d.spread_bps === "number" && isFinite(d.spread_bps) && Math.floor(d.spread_bps) === d.spread_bps && d.spread_bps >= 0 && d.spread_bps <= 10000 ? d.spread_bps : null;
    return { x: x, f: f, t: t, treasury: d.treasury_address, validUntil: d.valid_until, provider: clip(String(d.provider), 32), spreadBps: spread };
  }
  /** Public label for a quote's swap provider id: never shows an internal provider name. */
  function swapPartnerLabel(provider) {
    return String(provider).trim().toLowerCase() === "mock" ? "the simulated swap partner (testnet-10)" : "our swap liquidity partner";
  }
  /** A settlement must describe this checkout: same session and rail, X + F = total, outputs match, deposit != treasury. */
  function checkStableSettlement(d, expect) {
    expect = expect || {};
    if (!d || typeof d !== "object" || typeof d.id !== "string" || !UUID_RE.test(d.id) || (expect.id && d.id !== expect.id)) return null;
    if (typeof d.session_id !== "string" || !SESSION_RE.test(d.session_id) || (expect.sessionId && d.session_id !== expect.sessionId)) return null;
    if (!hasOwn(STABLE_RAILS, d.rail) || !STABLE_RAILS[d.rail].stable || (expect.rail && d.rail !== expect.rail)) return null;
    if (SWAP_STATUSES.indexOf(d.status) < 0) return null;
    if (expect.usd !== undefined && !usdMatches(d.merchant_payout_usd, expect.usd)) return null;
    var x = sompiOf(d.swap_input_sompi), f = sompiOf(d.protocol_fee_sompi), t = sompiOf(d.total_buyer_sompi);
    if (x === null || f === null || t === null || x <= BigInt(0) || x + f !== t) return null;
    if (!kasTestAddr(d.swap_deposit_address) || !kasTestAddr(d.treasury_address) || d.swap_deposit_address.toLowerCase() === d.treasury_address.toLowerCase()) return null;
    if (d.outputs !== undefined) {
      // Two outputs, or only the swap deposit when the protocol fee is 0 (testnet-10 launch tier).
      if (!Array.isArray(d.outputs) || d.outputs.length !== (f === BigInt(0) ? 1 : 2)) return null;
      var o1 = d.outputs[0], o2 = d.outputs[1];
      if (!o1 || o1.role !== "swap_deposit" || o1.address !== d.swap_deposit_address || sompiOf(o1.amount_sompi) !== x) return null;
      if (f > BigInt(0) && (!o2 || o2.role !== "protocol_fee" || o2.address !== d.treasury_address || sompiOf(o2.amount_sompi) !== f)) return null;
    }
    function hx(v, re) { return v === null || v === undefined || (typeof v === "string" && re.test(v)); }
    if (!hx(d.buyer_kas_txid, /^[0-9a-f]{64}$/i) || !hx(d.swap_tx_hash, /^(0x)?[0-9a-f]{64}$/i) || !hx(d.merchant_stablecoin_tx_hash, /^(0x)?[0-9a-f]{64}$/i)) return null;
    if (typeof d.quote_expires_at !== "string" || !isFinite(Date.parse(d.quote_expires_at))) return null;
    return d;
  }
  /** Status + raw provider_status -> what the buyer sees ("verifying" / "hold" are a KYC / AML review hold). */
  function describeSwap(status, providerStatus) {
    var s = SWAP_STATUSES.indexOf(status) >= 0 ? status : "waiting";
    var raw = typeof providerStatus === "string" ? providerStatus.trim().toLowerCase() : "";
    if (s === "confirming" && HOLD_STATUSES.indexOf(raw) >= 0) {
      return { status: s, step: 1, hold: true, terminal: false, tone: "hold", title: "Verification hold (KYC/AML review)",
        detail: "The swap provider is reviewing this payment. Funds stay with the provider until the review clears; if it does not, the KAS is refunded to your refund address. No action is needed right now." };
    }
    var map = {
      created: [0, "neutral", "Waiting for payment", "Send ONE " + (IS_MAINNET ? "Kaspa" : "testnet-10") + " transaction exactly as shown before the quote expires."],
      waiting: [0, "neutral", "Waiting for payment", "Send ONE " + (IS_MAINNET ? "Kaspa" : "testnet-10") + " transaction exactly as shown before the quote expires."],
      confirming: [1, "progress", "Confirming on Kaspa", "Your payment was found and is being confirmed on Kaspa."],
      exchanging: [2, "progress", "Exchanging KAS", "The swap provider is exchanging the deposit at the fixed rate."],
      sending: [3, "progress", "Sending the merchant payout", "The stablecoin payout is on its way to the merchant."],
      finished: [5, "success", "Finished", "The merchant received the exact invoice amount. All three settlement hashes are recorded."],
      refunded: [-1, "warning", "Refunded to you", "The swap did not complete, so the provider returned the KAS to your refund address."],
      expired: [-1, "warning", "Quote expired", "No valid payment arrived before the fixed-rate quote expired. Start a new checkout; do not pay this one."],
      failed: [-1, "danger", "Settlement failed", "The swap could not be completed. Any deposit the provider received is refunded to your refund address."]
    };
    var m = map[s];
    return { status: s, step: m[0], hold: false, terminal: s === "finished" || s === "refunded" || s === "expired" || s === "failed", tone: m[1], title: m[2], detail: m[3] };
  }
  function centsOverCap(cents, capUsd) {
    var m = /^(\d{1,9})(?:\.(\d{1,6}))?$/.exec(String(capUsd || ""));
    if (!m) return false;
    var capCents = Number(m[1]) * 100 + Number(((m[2] || "") + "00").slice(0, 2));
    return cents > capCents;
  }
  function capText(v) {
    var m = /^(\d+)(?:\.(\d+))?$/.exec(String(v));
    if (!m) return "$" + clip(String(v), 16);
    var frac = (m[2] || "").replace(/0+$/, "");
    return "$" + m[1].replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (frac ? "." + (frac + "0").slice(0, Math.max(2, frac.length)) : "");
  }
  function betaText(c) {
    return "Stablecoin limits: " + capText(c.checkout) + " per checkout \u00b7 " + capText(c.merchant) + " per merchant per day \u00b7 " + capText(c.global) + " global per day." + (IS_MAINNET ? "" : " Kaspa testnet-10 only.");
  }
  function groupInt(n) { return n.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ","); }
  function shortHex(v) { return v.length > 22 ? v.slice(0, 12) + "\u2026" + v.slice(-8) : v; }

  // ---- checkout sheet ---------------------------------------------------------------------------------------
  var sheet = null;

  function closeCheckout() {
    if (!sheet) return;
    if (sheet.poll) clearInterval(sheet.poll);
    if (sheet.tick) clearInterval(sheet.tick);
    if (sheet.sc) { if (sheet.sc.poll) clearInterval(sheet.sc.poll); if (sheet.sc.tick) clearInterval(sheet.sc.tick); }
    for (var i = 0; i < sheet.timers.length; i++) clearTimeout(sheet.timers[i]);
    if (sheet.cleanups) { for (var j = 0; j < sheet.cleanups.length; j++) { try { sheet.cleanups[j](); } catch (e) { /* ignore */ } } }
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
    var currency = normCurrency(opts.currency !== undefined ? opts.currency : config.currency);
    var price = parseFiatPrice(opts.amount !== undefined ? opts.amount : opts.price, currency);
    if (!price) throw new Error("KasGate Pay: invalid " + currency + " amount");
    var fiatDisplay = formatFiat(price.amount, currency);
    var requestedRail = railNorm(opts.settlement);
    var railId = isOfferedRail(requestedRail) ? requestedRail : isKusdtSettlement(requestedRail) ? "kusdt:kaspa" : config.settlement;
    var railComingSoon = isComingSoonSettlement(railId) || (railId === "kusdt:kaspa" && !KUSDT_ENABLED);
    var kusdtCheckout = railId === "kusdt:kaspa" && KUSDT_ENABLED;
    var address = typeof opts.address === "string" && opts.address.trim() ? opts.address.trim() : config.address;
    var merchant = clip(typeof opts.merchant === "string" && opts.merchant ? opts.merchant : config.merchant, 80) || "Merchant";
    var merchantId = typeof opts.merchantId === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(opts.merchantId) ? opts.merchantId
      : (typeof opts.merchant === "string" && opts.merchant ? merchantIdFrom(merchant) : config.merchantId);
    var item = clip(typeof opts.item === "string" && opts.item ? opts.item : "Item", 200) || "Item";
    // Demo / sandbox checkouts exist only on testnet-10: never on kaspa:mainnet, whatever the page asks for.
    var wantDemo = !IS_MAINNET && (typeof opts.demo === "boolean" ? opts.demo : config.demo);
    var asset = railId.split(":")[0].toUpperCase();
    var chain = railId.split(":")[1];
    function given(v, fallback) { return v !== undefined && v !== null && v !== "" ? v : fallback; }
    var orderId = given(opts.orderId, config.orderId);
    var invoiceId = given(opts.invoiceId, config.invoiceId);
    var sku = given(opts.sku, config.sku);
    if (orderId && !orderRef(orderId)) throw new Error("KasGate Pay: invalid data-order-id (1-128 characters of A-Z a-z 0-9 _ . : # / -)");
    if (invoiceId && !orderRef(invoiceId)) throw new Error("KasGate Pay: invalid data-invoice-id (1-128 characters of A-Z a-z 0-9 _ . : # / -)");
    if (sku && !skuOf(sku)) throw new Error("KasGate Pay: invalid data-sku");
    var lineItems = parseItems(given(opts.items, config.items));
    if (lineItems === false) throw new Error("KasGate Pay: invalid data-items (JSON array of {name, sku?, quantity, unit_usd}, at most 50)");
    // Fail closed: itemized lines must add up to the bound price to the cent.
    if (lineItems && lineItems.cents !== price.cents) throw new Error("KasGate Pay: data-items total does not match the price");
    var refundAddress = typeof opts.customerRefundAddress === "string" ? opts.customerRefundAddress.trim() : "";
    if (refundAddress && !isRefundAddress(refundAddress)) throw new Error("KasGate Pay: invalid customer refund address");
    closeCheckout();

    var host = document.createElement("div");
    host.setAttribute("data-kasgate-pay-sheet", "");
    var root = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
    root.appendChild(h("style", { text: SHEET_CSS }));

    var st = {
      host: host, root: root, timers: [], cleanups: [], poll: null, tick: null, mode: "pending", session: null, receipt: null, settling: false, rateExpired: false, itemized: null, itemizedRaw: null,
      prevOverflow: document.documentElement.style.overflow, returnFocus: document.activeElement, onKey: null
    };
    sheet = st;
    var rail = RAILS[railId] || (railId === "kusdt:kaspa" ? { label: "kUSDT on Kaspa L1", badge: "kUSDT on Kaspa L1", format: "kaspatest", direct: false } : undefined);

    var closeBtn = h("button", { className: "close", type: "button", "aria-label": "Close KasGate Pay", text: "\u00d7", onclick: closeCheckout });
    var modeBadge = h("span", { className: "badge tn", text: IS_MAINNET ? "Mainnet" : "Testnet 10" });
    var heroCountdownEl = h("span", { className: "hero-cd", "data-kasgate-hero-countdown": "", "aria-label": "Time remaining", text: "--:--" });
    var kasEl = h("div", { className: "hero-kas", "data-kasgate-hero-kas": "", text: "Fetching live " + NET_TAG + "KAS quote\u2026" });
    var detailsSompiEl = h("span", { className: "v mono", "data-kasgate-details-sompi": "", text: "--" });
    var rateEl = h("span", { className: "v", text: "\u2014" });
    var depositEl = h("div", { className: "mono", text: "Preparing\u2026" });
    var depositCopy = h("button", { className: "link", type: "button", text: "Copy", "aria-label": "Copy " + NET_TAG + "deposit address", onclick: function () {
      if (st.session) copyText(st.session.deposit_address, depositCopy);
    } });
    var statusEl = h("div", { className: "msg note", role: "status", "aria-live": "polite", text: "" });
    var payoutEl = h("div", { className: "msg note mono", "data-kasgate-payout": "" });
    var stepEls = [];
    var stepList = h("ol", { className: "steps", "aria-label": "Payment progress" });
    var directWrap = null;
    for (var i = 0; i < STEPS.length; i++) {
      var dot = h("span", { className: "dot", text: String(i + 1) });
      var li = h("li", { className: "step", "data-step": String(i + 1) }, [dot, h("span", { text: i === 2 && !rail.direct ? "Settling " + asset : STEPS[i] })]);
      stepEls.push({ li: li, dot: dot });
      stepList.appendChild(li);
    }
    var simulateBtn = h("button", { className: "btn primary", type: "button", disabled: "disabled", hidden: "hidden", "data-kasgate-simulate": "", onclick: function () { simulate(); } }, [svgMark(18), "Simulate TN10 Payment"]);
    var txInput = h("input", { id: "kgp-txid", type: "text", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "64", placeholder: "64-character " + NET_TAG + "transaction id" });
    var txBtn = h("button", { className: "btn secondary", type: "button", disabled: "disabled", text: "Submit " + NET_TAG + "txid", onclick: function () { submitTxid(); } });
    var txMsg = h("div", { className: "msg", role: "status", "aria-live": "polite" });
    var retryBtn = h("button", { className: "btn primary", type: "button", hidden: "hidden", "data-kasgate-retry": "", text: "Retry", onclick: function () { openCheckout(opts); } });
    var txCard = h("div", { className: "card", "data-kasgate-txid": "" }, [
      h("div", { className: "field" }, [h("label", { for: "kgp-txid", text: "Already paid? Paste your " + NET_TAG + "txid" }), txInput]),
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

    var lockedEl = h("span", { className: "vw", "data-kasgate-locked-price": "", text: "\u2014" });
    var countdownEl = h("span", { className: "vw cd", "data-kasgate-countdown": "", "aria-label": "Rate lock time remaining", text: "--:--" });
    var lockMsg = h("div", { className: "msg note", role: "status", "aria-live": "polite", "data-kasgate-rate-msg": "" });
    var refreshBtn = h("button", { className: "btn secondary", type: "button", hidden: "hidden", "data-kasgate-refresh": "", text: "Refresh quote", onclick: function () { openCheckout(opts); } });
    var lockCard = h("div", { className: "card", "data-kasgate-rate-lock": "" }, [
      h("div", { className: "row" }, [h("span", { className: "kw", text: "Locked price" }), lockedEl]),
      h("div", { className: "row" }, [h("span", { className: "kw", text: "Rate locked for" }), countdownEl]),
      lockMsg,
      h("div", { style: "margin-top:8px" }, [refreshBtn])
    ]);
    var itemizedBody = h("div", { "data-kasgate-itemized-body": "" });
    var itemizedCopy = h("button", { className: "link", type: "button", text: "Copy JSON", "aria-label": "Copy itemized receipt JSON", onclick: function () { if (st.itemizedRaw) copyText(verbatimJson(st.itemizedRaw), itemizedCopy); } });
    var itemizedDownload = h("button", { className: "link", type: "button", text: "Download JSON", "aria-label": "Download itemized receipt JSON", onclick: function () {
      if (st.itemizedRaw) downloadJson(st.itemizedRaw, "kasgate-receipt-" + (st.itemized.receipt_id || st.itemized.session_id) + ".json", true);
    } });
    var itemizedNote = h("div", { className: "msg note" });
    var itemizedCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-itemized-receipt": "" }, [
      h("div", { className: "head" }, [h("strong", { text: "Itemized receipt" }), h("div", { className: "acts" }, [itemizedCopy, itemizedDownload])]),
      itemizedNote,
      itemizedBody
    ]);
    var orderLine = orderId || invoiceId ? h("div", { className: "sub mono", "data-kasgate-order": "", text: (orderId ? "Order " + orderId : "") + (orderId && invoiceId ? " \u00b7 " : "") + (invoiceId ? "Invoice " + invoiceId : "") }) : null;

    // ---- Pre-sign fee preview (Call / Order, KasGate Fee, L1 Network Fee, Swap spread) ----
    function feePreview(kind) {
      var rows = {};
      function line(key, label) {
        var v = h("span", { className: "vw", "data-kasgate-fee-value": key });
        var d = h("div", { className: "sub", "data-kasgate-fee-note": key });
        var box = h("div", { className: "fl", "data-kasgate-fee-line": key }, [h("div", { className: "row" }, [h("span", { className: "kw", text: label }), v]), d]);
        rows[key] = { v: v, d: d, box: box };
        return box;
      }
      var el = h("div", { className: "card", hidden: kind === "stable" ? "hidden" : null, "data-kasgate-fee-preview": kind }, [
        h("div", { className: "head" }, [h("strong", { text: "Before you pay" }), h("span", { className: "badge rail", text: "No hidden fees" })]),
        line("order", "Call / Order"),
        line("kasgate_fee", "KasGate Fee"),
        line("network_fee", "L1 Network Fee"),
        line("swap_spread", SWAP_SPREAD_LABEL)
      ]);
      function set(key, value, note) {
        var r = rows[key];
        if (value === null) { r.box.setAttribute("hidden", "hidden"); return; }
        r.box.removeAttribute("hidden");
        r.v.textContent = value;
        r.d.textContent = note || "";
      }
      return { el: el, set: set };
    }
    function kasText(sompi) { return sompiToKas(sompi) + " KAS"; }
    function setNetworkFee(fp) { fp.set("network_fee", "\u2248 " + kasText(BigInt(L1_FEE_ESTIMATE_SOMPI)), "Estimated. Paid at cost to Kaspa miners by your wallet; KasGate keeps none of it."); }
    var directFees = feePreview("direct");
    directFees.set("order", fiatDisplay, "Fetching the KAS amount\u2026");
    directFees.set("kasgate_fee", PAY_FEE_RULE, "Included in the price and paid from the merchant's amount.");
    setNetworkFee(directFees);
    directFees.set("swap_spread", null);
    function renderDirectFees(s) {
      var gross = sompiOf(s.quoted_sompi);
      if (gross === null) return;
      var fee = kasToSompi(typeof s.platform_fee_kas === "string" ? s.platform_fee_kas : "");
      if (fee === null) fee = platformFee(gross);
      directFees.set("order", fiatDisplay, kasText(gross) + " at the locked rate");
      directFees.set("kasgate_fee", fee === BigInt(0) ? "0 KAS" : kasText(fee),
        (fee === BigInt(0) ? (gross >= BigInt(2667000000) ? "0% (testnet-10 launch tier)" : "0% under 26.67 KAS") : "0.75% from 26.67 KAS") + ". Included in the price; the merchant pays it, you pay nothing extra.");
      setNetworkFee(directFees);
      directFees.set("swap_spread", null);
    }
    function renderStableFees(x, f) {
      var bps = sc.quote && typeof sc.quote.spreadBps === "number" ? sc.quote.spreadBps : null;
      scFees.set("order", "$" + price.amount, "The merchant receives exactly $" + price.amount + " " + STABLE_RAILS[sc.rail].asset + ".");
      scFees.set("kasgate_fee", f === BigInt(0) ? "0 KAS" : kasText(f),
        f === BigInt(0) ? (sc.feeBps === 0 ? (IS_MAINNET ? "0% on-chain protocol fee (single-output swap)." : "0% (testnet-10 launch tier).") : "0% under 26.67 KAS.") : feePctText() + " from 26.67 KAS. Sent as its own output to KasGate.");
      setNetworkFee(scFees);
      scFees.set("swap_spread", bps === null ? "Inside output 1" : "\u2248 " + kasText((x * BigInt(bps)) / BigInt(10000)),
        (bps === null ? "Set by the live fixed-rate quote" : "\u2248 " + (bps / 100) + "% of the swap deposit") + ". The locked fixed-rate quote includes conversion, network and swap liquidity partner costs. The exact KAS sent and the exact stablecoin received are shown before you confirm.");
      scFees.el.removeAttribute("hidden");
    }
    function legalUrl(path) { return config.legalBase + path; }
    function consentLine() {
      return h("div", { className: "consent", "data-kasgate-consent": "" }, [
        "By paying you agree to the ",
        h("a", { href: legalUrl("/legal/terms"), target: "_blank", rel: "noopener noreferrer", text: "Terms" }),
        " and the ",
        h("a", { href: legalUrl("/legal/risk"), target: "_blank", rel: "noopener noreferrer", text: "Risk Disclosure" }),
        "."
      ]);
    }

    // ---- Multi-wallet: KasWare extension + universal kaspa: URI (QR, deep link, copy) ----
    function wireWalletFallback(linkEl, hintEl) {
      var timerId = null;
      var activeCleanup = null;
      function clearPending() {
        if (timerId !== null) { clearTimeout(timerId); timerId = null; }
        if (activeCleanup) { activeCleanup(); activeCleanup = null; }
      }
      st.cleanups.push(clearPending);
      linkEl.addEventListener("click", function () {
        clearPending();
        hintEl.setAttribute("hidden", "hidden");
        function onAway() {
          if (typeof document !== "undefined" && document.hidden) clearPending();
        }
        function onLeave() { clearPending(); }
        if (typeof document !== "undefined" && document.addEventListener) document.addEventListener("visibilitychange", onAway);
        if (typeof window !== "undefined" && window.addEventListener) {
          window.addEventListener("pagehide", onLeave);
          window.addEventListener("blur", onLeave);
        }
        activeCleanup = function () {
          if (typeof document !== "undefined" && document.removeEventListener) document.removeEventListener("visibilitychange", onAway);
          if (typeof window !== "undefined" && window.removeEventListener) {
            window.removeEventListener("pagehide", onLeave);
            window.removeEventListener("blur", onLeave);
          }
        };
        timerId = setTimeout(function () {
          timerId = null;
          if (activeCleanup) { activeCleanup(); activeCleanup = null; }
          if (!alive()) return;
          if (typeof document !== "undefined" && document.hidden) return;
          hintEl.textContent = WALLET_FALLBACK_HINT;
          hintEl.removeAttribute("hidden");
        }, 1000);
        st.timers.push(timerId);
      });
    }
    var qrMode = "amount";
    var qrBox = h("div", { className: "qr", "data-kasgate-qr": "" });
    var qrAmountBtn = h("button", { type: "button", "aria-pressed": "true", "data-kasgate-qr-mode": "amount", text: "Amount QR" });
    var qrPlainBtn = h("button", { type: "button", "aria-pressed": "false", "data-kasgate-qr-mode": "plain", text: "Plain address QR" });
    var qrToggle = h("div", { className: "qr-toggle", role: "group", "aria-label": "QR code format", "data-kasgate-qr-toggle": "" }, [qrAmountBtn, qrPlainBtn]);
    var qrClarityNote = h("div", { className: "sub", "data-kasgate-qr-clarity": "", text: QR_WALLET_CLARITY_COPY });
    var uriLink = h("a", { className: "btn primary", href: "#", "data-kasgate-open-wallet": "", text: "Open in Kaspa wallet" });
    var walletFallbackHint = h("div", { className: "wallet-hint", hidden: "hidden", role: "status", "aria-live": "polite", "data-kasgate-wallet-fallback-hint": "" });
    wireWalletFallback(uriLink, walletFallbackHint);
    var kaswareBtn = h("button", { className: "btn secondary", type: "button", hidden: "hidden", "data-kasgate-kasware": "", text: "Pay with KasWare", onclick: function () { payWithKasware(); } });
    var uriCopy = h("button", { className: "link", type: "button", text: "Copy link", "aria-label": "Copy kaspa: payment link", onclick: function () { if (st.payUri) copyText(st.payUri, uriCopy); } });
    var walletNote = h("div", { className: "sub", "data-kasgate-wallet-note": "" });
    var walletMsg = h("div", { className: "msg", role: "status", "aria-live": "polite", "data-kasgate-wallet-msg": "" });
    var directExactKas = "";
    var directKasAmt = h("span", { className: "vw", "data-kasgate-direct-kas": "" });
    var directKasCopy = copyBtn("Copy exact KAS amount", function () { return directExactKas; });
    var directAddrCopy = copyBtn("Copy " + NET_TAG + "deposit address", function () { return st.session && st.session.deposit_address ? st.session.deposit_address : ""; });
    var directPayRows = h("div", { "data-kasgate-direct-pay-rows": "" }, [
      h("div", { className: "row" }, [h("span", { className: "kw", text: "Exact KAS amount to send" }), h("span", { className: "amt-act" }, [directKasAmt, directKasCopy])]),
      h("div", { className: "row" }, [h("span", { className: "kw", text: "Deposit address" }), directAddrCopy])
    ]);
    var exchangePayIcon = (function () {
      var ns = "http://www.w3.org/2000/svg";
      var svg = document.createElementNS(ns, "svg");
      svg.setAttribute("viewBox", "0 0 24 24");
      svg.setAttribute("width", "16");
      svg.setAttribute("height", "16");
      svg.setAttribute("fill", "none");
      svg.setAttribute("stroke", "currentColor");
      svg.setAttribute("stroke-width", "2");
      svg.setAttribute("stroke-linecap", "round");
      svg.setAttribute("stroke-linejoin", "round");
      svg.setAttribute("aria-hidden", "true");
      svg.setAttribute("focusable", "false");
      var path = document.createElementNS(ns, "path");
      path.setAttribute("d", "M3 21h18M3 10h18M5 6l7-3 7 3M4 10v11M20 10v11M8 14v3M12 14v3M16 14v3");
      svg.appendChild(path);
      return svg;
    })();
    var exchangeSteps = h("ol", { "data-kasgate-exchange-steps": "" });
    for (var exchangeStepIndex = 0; exchangeStepIndex < EXCHANGE_PAY_COPY.steps.length; exchangeStepIndex++) {
      var exchangeStep = document.createElement("li");
      exchangeStep.textContent = EXCHANGE_PAY_COPY.steps[exchangeStepIndex];
      exchangeSteps.appendChild(exchangeStep);
    }
    var exchangePay = h("div", { className: "exchange-pay", "data-kasgate-exchange-pay": "" }, [
      h("p", { className: "exchange-pay-label" }, [exchangePayIcon, EXCHANGE_PAY_COPY.label]),
      directPayRows,
      exchangeSteps
    ]);
    function setDirectQrMode(nextMode) {
      qrMode = nextMode === "plain" ? "plain" : "amount";
      qrAmountBtn.setAttribute("aria-pressed", qrMode === "amount" ? "true" : "false");
      qrPlainBtn.setAttribute("aria-pressed", qrMode === "plain" ? "true" : "false");
      if (st.payUri && st.plainAddr) drawQr(qrMode === "amount" ? st.payUri : st.plainAddr);
    }
    qrAmountBtn.addEventListener("click", function () { setDirectQrMode("amount"); });
    qrPlainBtn.addEventListener("click", function () { setDirectQrMode("plain"); });
    var walletCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-wallets": "" }, [
      h("div", { className: "head" }, [h("strong", { text: "Pay from any Kaspa wallet" }), uriCopy]),
      h("div", { className: "stack", style: "margin-top:8px" }, [uriLink, kaswareBtn]),
      walletFallbackHint,
      qrToggle,
      qrClarityNote,
      walletNote,
      qrBox,
      exchangePay,
      walletMsg,
      consentLine()
    ]);
    function kaswareReady() { return !!(window.kasware && typeof window.kasware.sendKaspa === "function"); }
    function paymentUri(addr, sompi) { return buildSingleOutputUri(addr, sompi, 1); }
    function qrPayload(addr) { return buildPlainQrAddress(addr, 1); }
    function drawQrInto(box, text) {
      while (box.firstChild) box.removeChild(box.firstChild);
      try {
        var m = KGQR.encodeQr(text);
        var dim = m.size + 8, ns = "http://www.w3.org/2000/svg";
        var svg = document.createElementNS(ns, "svg");
        svg.setAttribute("viewBox", "0 0 " + dim + " " + dim);
        svg.setAttribute("role", "img");
        svg.setAttribute("aria-label", "Kaspa payment QR code");
        svg.setAttribute("shape-rendering", "crispEdges");
        var bg = document.createElementNS(ns, "rect");
        bg.setAttribute("width", String(dim)); bg.setAttribute("height", String(dim)); bg.setAttribute("fill", "#ffffff");
        var path = document.createElementNS(ns, "path");
        path.setAttribute("d", KGQR.qrSvgPath(m, 4)); path.setAttribute("fill", "#000000");
        svg.appendChild(bg); svg.appendChild(path);
        box.appendChild(svg);
      } catch (e) { /* no QR; the link and copy button still work */ }
    }
    function drawQr(text) { drawQrInto(qrBox, text); }
    function sessionNamesKusdt(s) {
      if (!s || typeof s !== "object") return false;
      var names = [s.rail, s.settlement_rail, s.settlement_asset, s.settlement];
      for (var i = 0; i < names.length; i++) if (isKusdtSettlement(names[i])) return true;
      if (typeof s.settlement_asset === "string" && typeof s.settlement_chain === "string" && isKusdtSettlement(s.settlement_asset.trim() + ":" + s.settlement_chain.trim())) return true;
      if (s.kusdt_settlement && typeof s.kusdt_settlement === "object") return true;
      return !!(s.stablecoin_settlement && typeof s.stablecoin_settlement === "object" && isKusdtSettlement(s.stablecoin_settlement.rail));
    }
    function renderWallet(s) {
      // A kUSDT session never shows a KAS QR code: on Testnet 10 the kUSDT card handles it, elsewhere no QR is drawn.
      if (kusdtCheckout || sessionNamesKusdt(s)) { walletCard.setAttribute("hidden", "hidden"); return; }
      var amt = sompiOf(s.quoted_sompi);
      if (amt === null || amt <= BigInt(0) || !kasTestAddr(s.deposit_address) || s.status !== "pending") { walletCard.setAttribute("hidden", "hidden"); return; }
      st.payUri = paymentUri(s.deposit_address, amt);
      st.plainAddr = qrPayload(s.deposit_address);
      drawQr(qrMode === "amount" ? st.payUri : st.plainAddr);
      directExactKas = sompiToKas(amt);
      directKasAmt.textContent = directExactKas + " KAS";
      var live = st.mode === "live";
      if (live) {
        uriLink.setAttribute("href", st.payUri);
        uriLink.removeAttribute("hidden");
        walletNote.textContent = "";
      } else {
        uriLink.setAttribute("hidden", "hidden");
        walletNote.textContent = "Sandbox demo: this QR shows the payment format only. Do not send KAS to it.";
      }
      if (live && kaswareReady()) kaswareBtn.removeAttribute("hidden"); else kaswareBtn.setAttribute("hidden", "hidden");
      walletCard.removeAttribute("hidden");
    }
    function txidOf(res) {
      if (typeof res !== "string") return null;
      var t = res.trim().toLowerCase();
      if (/^[0-9a-f]{64}$/.test(t)) return t;
      try {
        var o = JSON.parse(res);
        var keys = ["id", "transactionId", "txid", "txId"];
        for (var k = 0; o && typeof o === "object" && k < keys.length; k++) {
          var v = o[keys[k]];
          if (typeof v === "string" && /^[0-9a-f]{64}$/.test(v.trim().toLowerCase())) return v.trim().toLowerCase();
        }
      } catch (e) { /* not JSON */ }
      return null;
    }
    function payWithKasware() {
      var w = window.kasware;
      if (!st.session || st.mode !== "live" || st.settling || !kaswareReady()) return;
      var amt = sompiOf(st.session.quoted_sompi);
      if (amt === null || amt <= BigInt(0) || amt > BigInt(9007199254740991)) return;
      var to = st.session.deposit_address;
      kaswareBtn.setAttribute("disabled", "disabled");
      walletMsg.className = "msg note";
      walletMsg.textContent = "Confirm the payment in KasWare\u2026";
      Promise.resolve(typeof w.requestAccounts === "function" ? w.requestAccounts() : null).then(function () {
        return w.sendKaspa(to, Number(amt));
      }).then(function (res) {
        if (!alive()) return;
        kaswareBtn.removeAttribute("disabled");
        var txid = txidOf(res);
        if (!txid) { walletMsg.className = "msg err"; walletMsg.textContent = "KasWare did not return a transaction id. If you paid, paste the txid below."; return; }
        walletMsg.className = "msg ok";
        walletMsg.textContent = "Sent from KasWare. Confirming on Kaspa\u2026";
        txInput.value = txid;
        submitTxid();
      }, function (e) {
        if (!alive()) return;
        kaswareBtn.removeAttribute("disabled");
        var text = e && e.message ? String(e.message) : String(e || "");
        walletMsg.className = "msg err";
        walletMsg.textContent = /reject|denied|cancel|declined|closed/i.test(text) || (e && e.code === 4001) ? "Payment cancelled in KasWare." : "KasWare could not send this payment. You can scan the QR code instead.";
      });
    }

    var addressOk = railId === "kusdt:kaspa" ? (KUSDT_ENABLED && validateAddress("kas:kaspa", address)) : validateAddress(railId, address);

    // ---- Wave 4C rail selector + non-custodial stablecoin checkout UI ----
    var sc = { kasSeen: false, rail: "direct:kas", cfg: null, cfgState: "idle", quote: null, settlement: null, sim: false, busy: false, poll: null, tick: null, caps: BETA_DEFAULT, feeBps: FEE_BPS_DEFAULT, feeMin: FEE_MIN_DEFAULT, o1Kas: "" };
    st.sc = sc;
    var payoutOpts = opts.stablecoinPayouts && typeof opts.stablecoinPayouts === "object" ? opts.stablecoinPayouts : {};
    function payoutFor(id) {
      var given = typeof payoutOpts[id] === "string" ? payoutOpts[id].trim() : "";
      if (given) return given;
      if (config.payouts[id]) return config.payouts[id];
      return STABLE_RAILS[id] && STABLE_RAILS[id].payoutRail === railId ? address : "";
    }
    var railBtns = {};
    var railGroup = h("div", { className: "seg", role: "radiogroup", "aria-label": "Settlement rail", "data-kasgate-rail-selector": "" });
    for (var ri = 0; ri < STABLE_ORDER.length; ri++) {
      (function (id) {
        var r = STABLE_RAILS[id];
        var b = h("button", { type: "button", role: "radio", "aria-checked": id === sc.rail ? "true" : "false", "data-kasgate-rail": id, onclick: function () { selectRail(id); } }, [
          h("span", { className: "segt", text: r.label }), h("span", { className: "segs", text: r.sub })
        ]);
        railBtns[id] = b;
        railGroup.appendChild(b);
      })(STABLE_ORDER[ri]);
    }
    for (var ci = 0; ci < COMING_SOON_RAILS.length; ci++) {
      (function (c) {
        var b = h("button", { type: "button", role: "radio", "aria-checked": "false", "aria-disabled": "true", disabled: "disabled", "data-kasgate-rail": c.id, "data-kasgate-rail-status": "coming_soon", title: c.label + ": " + COMING_SOON_TEXT }, [
          h("span", { className: "segt", text: c.label }), h("span", { className: "segs soon", text: COMING_SOON_TEXT })
        ]);
        railBtns[c.id] = b;
        railGroup.appendChild(b);
      })(COMING_SOON_RAILS[ci]);
    }
    if (KUSDT_ENABLED) {
      (function () {
        var kAttrs = { type: "button", role: "radio", "aria-checked": "false", "data-kasgate-rail": "kusdt:kaspa", "data-kasgate-rail-status": "experimental", title: "kUSDT on Kaspa L1 \u00b7 " + KUSDT_STATUS + ". " + KUSDT_SUB, onclick: function () { selectKusdt(); } };
        var k = h("button", kAttrs, [
          h("span", { className: "segt", text: "kUSDT on Kaspa L1 \u00b7 " + KUSDT_STATUS }),
          h("span", { className: "segs", text: KUSDT_SUB })
        ]);
        k.style.gridColumn = "1 / -1";
        railBtns["kusdt:kaspa"] = k;
        railGroup.appendChild(k);
      })();
    }
    var railNote = h("div", { className: "msg note", role: "status", "data-kasgate-rail-note": "" });
    var railCard = h("div", { className: "card", "data-kasgate-rail-card": "" }, [
      h("div", { className: "k", style: "font-size:13px;margin-bottom:8px", text: "Pay with" }),
      railGroup,
      railNote
    ]);
    var capsEl = h("div", { className: "caps", "data-kasgate-beta-caps": "", text: betaText(BETA_DEFAULT) });
    var scModeEl = h("span", { className: "badge tn", "data-kasgate-swap-mode": "", text: IS_MAINNET ? "Live swap provider \u00b7 mainnet" : "MockSwapProvider \u00b7 testnet-10" });
    var scReceives = h("div", { style: "font-weight:600;font-size:14px;margin-top:8px;overflow-wrap:anywhere", "data-kasgate-merchant-receives": "" });
    var scPayoutLabel = h("span", { className: "k" });
    var scPayoutEl = h("div", { className: "mono", style: "margin-top:4px", "data-kasgate-stable-payout": "" });
    var refundMsg = h("div", { className: "msg err", role: "alert", "data-kasgate-refund-error": "" });
    var refundInput = h("input", { id: "kgp-refund", type: "text", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "128",
      placeholder: KASPA_HRP + ":\u2026 (your own wallet)", "aria-describedby": "kgp-refund-help", "data-kasgate-refund-input": "",
      oninput: function () { refundMsg.textContent = ""; refundInput.removeAttribute("aria-invalid"); } });
    var quoteBtn = h("button", { className: "btn primary", type: "button", "data-kasgate-stable-quote": "", onclick: function () { getStableQuote(); } }, [svgMark(18), "Get quote"]);
    var lockBtn = h("button", { className: "btn primary", type: "button", hidden: "hidden", "data-kasgate-stable-lock": "", text: "Lock quote & show what to pay", onclick: function () { openStableSettlement(); } });
    var scMsg = h("div", { className: "msg note", role: "status", "aria-live": "polite", "data-kasgate-stable-msg": "" });
    function copyBtn(label, get) {
      var b = h("button", { className: "link", type: "button", text: "Copy", "aria-label": label, onclick: function () { var v = get(); if (v) copyText(v, b); } });
      return b;
    }
    var o1Amt = h("span", { className: "vw", "data-kasgate-output1-kas": "" });
    var o1AmtCopy = copyBtn("Copy exact KAS amount", function () { return sc.o1Kas || ""; });
    o1AmtCopy.hidden = true;
    var o1Sompi = h("div", { className: "sub mono", "data-kasgate-output1-sompi": "" });
    var o1Addr = h("div", { className: "mono", "data-kasgate-output1-address": "" });
    var o1Copy = copyBtn("Copy swap deposit address", function () { return sc.settlement ? sc.settlement.swap_deposit_address : ""; });
    var scQrMode = "amount";
    var scQrUri = "";
    var scQrPlain = "";
    var scQrBox = h("div", { className: "qr", "data-kasgate-stable-qr": "" });
    var scQrAmountBtn = h("button", { type: "button", "aria-pressed": "true", "data-kasgate-stable-qr-mode": "amount", text: "Amount QR" });
    var scQrPlainBtn = h("button", { type: "button", "aria-pressed": "false", "data-kasgate-stable-qr-mode": "plain", text: "Plain address QR" });
    var scQrToggle = h("div", { className: "qr-toggle", role: "group", "aria-label": "QR code format", "data-kasgate-stable-qr-toggle": "" }, [scQrAmountBtn, scQrPlainBtn]);
    var scQrHelp = h("div", { className: "sub", "data-kasgate-stable-qr-help": "", text: QR_WALLET_CLARITY_COPY });
    var scUriLink = h("a", { className: "btn primary", href: "#", "data-kasgate-stable-open-wallet": "", text: "Open in Kaspa wallet" });
    var scWalletFallbackHint = h("div", { className: "wallet-hint", hidden: "hidden", role: "status", "aria-live": "polite", "data-kasgate-stable-wallet-fallback-hint": "" });
    wireWalletFallback(scUriLink, scWalletFallbackHint);
    function setStableQrMode(nextMode) {
      scQrMode = nextMode === "plain" ? "plain" : "amount";
      scQrAmountBtn.setAttribute("aria-pressed", scQrMode === "amount" ? "true" : "false");
      scQrPlainBtn.setAttribute("aria-pressed", scQrMode === "plain" ? "true" : "false");
      if (scQrUri && scQrPlain) drawQrInto(scQrBox, scQrMode === "amount" ? scQrUri : scQrPlain);
    }
    scQrAmountBtn.addEventListener("click", function () { setStableQrMode("amount"); });
    scQrPlainBtn.addEventListener("click", function () { setStableQrMode("plain"); });
    var scQrWrap = h("div", { className: "out", hidden: "hidden", "data-kasgate-stable-qr-card": "" }, [
      h("div", { className: "stack" }, [scUriLink]),
      scWalletFallbackHint,
      scQrToggle,
      scQrHelp,
      scQrBox
    ]);
    var o2Amt = h("span", { className: "vw", "data-kasgate-output2-kas": "" });
    var o2Sompi = h("div", { className: "sub mono", "data-kasgate-output2-sompi": "" });
    var o2Title = h("span", { className: "kw", "data-kasgate-output2-title": "" });
    /** "0.75%" / "0.2 KAS" from the gateway's /config (platform_fee_bps, platform_fee_min_sompi); defaults until it loads. */
    function feePctText() { var w = Math.floor(sc.feeBps / 100), f = sc.feeBps % 100; return w + (f ? "." + (f < 10 ? "0" : "") + String(f).replace(/0$/, "") : "") + "%"; }
    function feeMinText() { return sompiToKas(BigInt(sc.feeMin)).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "") + " KAS"; }
    function renderFeeTitle() { o2Title.textContent = sc.feeBps === 0 ? "Output 2 \u00b7 KasGate protocol fee (0%, launch tier)" : "Output 2 \u00b7 KasGate protocol fee (" + feePctText() + "; 0% while under the " + feeMinText() + " minimum)"; }
    var o2Addr = h("div", { className: "mono", "data-kasgate-output2-address": "" });
    var o2Copy = copyBtn("Copy KasGate treasury address", function () { return sc.settlement ? sc.settlement.treasury_address : sc.quote && sc.quote.treasury ? sc.quote.treasury : ""; });
    var totalAmt = h("span", { className: "vw tot", "data-kasgate-total-kas": "" });
    var scExpiry = h("span", { className: "vw cd", "data-kasgate-stable-countdown": "", text: "--:--" });
    var scBuyerNote = h("div", { className: "msg note", "data-kasgate-buyer-pays-all": "" });
    var bdTitle = h("strong", { "data-kasgate-breakdown-title": "", text: "One transaction" });
    var scFees = feePreview("stable");
    var breakdownCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-two-output": "" }, [
      h("div", { className: "head" }, [bdTitle, h("span", { className: "badge rail", text: "Buyer pays all" })]),
      scQrWrap,
      h("div", { className: "out", "data-kasgate-output": "1" }, [
        h("div", { className: "row" }, [h("span", { className: "kw", text: "Output 1 \u00b7 Swap deposit (provider)" }), h("span", { className: "amt-act" }, [o1Amt, o1AmtCopy])]), o1Sompi,
        h("div", { className: "addr" }, [o1Addr, o1Copy])
      ]),
      h("div", { className: "out", "data-kasgate-output": "2" }, [
        h("div", { className: "row" }, [o2Title, o2Amt]), o2Sompi,
        h("div", { className: "addr" }, [o2Addr, o2Copy])
      ]),
      h("div", { className: "row" }, [h("span", { className: "kw", text: "Total you send (one " + NET_TAG + "transaction)" }), totalAmt]),
      h("div", { className: "row" }, [h("span", { className: "kw", text: "Fixed-rate quote valid for" }), scExpiry]),
      scBuyerNote
    ]);
    var scTxInput = h("input", { id: "kgp-stable-txid", type: "text", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "64", placeholder: "64-character " + NET_TAG + "transaction id" });
    var scTxBtn = h("button", { className: "btn secondary", type: "button", "data-kasgate-stable-submit": "", text: "Submit " + NET_TAG + "txid", onclick: function () { submitStableTxid(); } });
    var scSimBtn = h("button", { className: "btn primary", type: "button", hidden: "hidden", "data-kasgate-stable-simulate": "", onclick: function () { simulateStablePayment(); } }, [svgMark(18), "Simulate TN10 payment"]);
    var scTxMsg = h("div", { className: "msg", role: "status", "aria-live": "polite" });
    var scFallback = h("details", { className: "fallback", "data-kasgate-stable-txid-fallback": "" }, [
      h("summary", { text: "Already paid? Paste txid" }),
      h("div", { className: "fb-body" }, [
        h("div", { className: "field" }, [h("label", { for: "kgp-stable-txid", text: "Optional fallback: paste your " + NET_TAG + "txid" }), scTxInput]),
        h("div", { className: "stack", style: "margin-top:8px" }, [scTxBtn]),
        scTxMsg
      ])
    ]);
    var scPayCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-stable-pay": "" }, [
      scSimBtn,
      scFallback
    ]);
    var swapStepEls = [];
    var swapList = h("ol", { className: "steps", "aria-label": "Swap progress", "data-kasgate-swap-steps": "" });
    for (var si = 0; si < SWAP_STEPS.length; si++) {
      var sdot = h("span", { className: "dot", text: String(si + 1) });
      var sli = h("li", { className: "step", "data-swap-step": String(si + 1) }, [sdot, h("span", { text: SWAP_STEPS[si] })]);
      swapStepEls.push({ li: sli, dot: sdot });
      swapList.appendChild(sli);
    }
    var bannerTitle = h("strong", { text: "" });
    var bannerDetail = h("span", { text: "" });
    var swapBanner = h("div", { className: "banner neutral", role: "status", "aria-live": "polite", "data-kasgate-swap-status": "" }, [bannerTitle, bannerDetail]);
    var scStatusCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-swap-lifecycle": "" }, [
      h("div", { className: "head" }, [h("strong", { text: "Swap status" }), scModeEl]),
      swapBanner,
      h("div", { style: "margin-top:8px" }, [swapList])
    ]);
    var hashBody = h("div", { "data-kasgate-hashes": "" });
    var hashCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-hash-card": "" }, [
      h("strong", { text: "Settlement hashes" }),
      h("div", { className: "sub", text: "Buyer KAS txid \u2192 provider order ID \u2192 provider deposit tx \u2192 merchant payout hash" }),
      hashBody
    ]);
    // Instant "Payment received on Kaspa" view for the 1-output USDC checkout: shown as soon as the buyer's KAS is
    // detected on Kaspa L1, so the buyer can close the window while USDC settles to the merchant in the background.
    var krIcon = h("div", { className: "krecv-ic", "aria-hidden": "true", text: "\u2713" });
    var krTitle = h("strong", { className: "krecv-h", "data-kasgate-kaspa-received-title": "" });
    var krSub = h("p", { className: "krecv-sub", "data-kasgate-kaspa-received-sub": "" });
    var krSpin = h("span", { className: "krecv-spin", "aria-hidden": "true" });
    var krPillText = h("span", { "data-kasgate-settlement-step": "" });
    var krPill = h("div", { className: "krecv-pill", "data-kasgate-settlement-indicator": "" }, [krSpin, krPillText]);
    var krKasLink = h("a", { href: "#", target: "_blank", rel: "noopener noreferrer", "data-kasgate-kaspa-tx-link": "", text: "View your KAS payment on the Kaspa explorer" });
    var krKasHex = h("div", { className: "mono", "data-kasgate-kaspa-tx": "" });
    var krKasRow = h("div", { hidden: "hidden", "data-kasgate-kaspa-tx-row": "" }, [krKasLink, krKasHex]);
    var krBaseLink = h("a", { href: "#", target: "_blank", rel: "noopener noreferrer", "data-kasgate-base-tx-link": "", text: "View the USDC payout on the Base explorer" });
    var krBaseHex = h("div", { className: "mono", "data-kasgate-base-tx": "" });
    var krBaseRow = h("div", { hidden: "hidden", "data-kasgate-base-tx-row": "" }, [krBaseLink, krBaseHex]);
    var krDone = h("button", { className: "btn secondary", type: "button", "data-kasgate-kaspa-received-close": "", text: "Close", onclick: function () { closeCheckout(); } });
    var kasRecvCard = h("div", { className: "card krecv", role: "status", "aria-live": "polite", hidden: "hidden", "data-kasgate-kaspa-received": "" }, [
      krIcon, krTitle, krSub, krPill,
      h("div", { className: "krecv-links" }, [krKasRow, krBaseRow]),
      h("div", { className: "stack", style: "margin-top:14px" }, [krDone]),
      kasgateLockup()
    ]);
    var scTopCard = h("div", { className: "card" }, [
        capsEl,
        scReceives,
        h("div", { className: "row", style: "display:block;margin-top:6px" }, [scPayoutLabel, scPayoutEl])
      ]);
    var stableWrap = h("div", { hidden: "hidden", "data-kasgate-stablecoin": "" });
    stableWrap.appendChild(kasRecvCard);
    stableWrap.appendChild(scTopCard);
    var scRest = [
      h("div", { className: "card", "data-kasgate-stable-setup": "" }, [
        h("div", { className: "field" }, [
          h("label", { for: "kgp-refund", text: "Your Kaspa refund address (buyer-owned)" }),
          refundInput,
          h("div", { id: "kgp-refund-help", className: "help", text: REFUND_HELP }),
          refundMsg
        ]),
        h("div", { className: "stack" }, [quoteBtn, lockBtn]),
        consentLine(),
        scMsg
      ]),
      scFees.el,
      breakdownCard,
      scPayCard,
      scStatusCard,
      hashCard
    ];
    for (var swi = 0; swi < scRest.length; swi++) stableWrap.appendChild(scRest[swi]);
    var scSetupCard = scRest[0];

    function makeBuyKasCard(getContext) {
      if (IS_MAINNET && !BUY_KAS_ENABLED) return null;
      var open = false;
      var toggle = h("button", { className: "coll-btn", type: "button", "aria-expanded": "false", "data-kasgate-buy-kas-toggle": "", text: "Don't have KAS yet?" });
      var step1 = h("li", { text: IS_MAINNET ? "Buy KAS with card and send it to this payment address or your Kaspa wallet." : "Get free Testnet KAS from the faucet and send it to this payment address or your Kaspa wallet." });
      var step2 = h("li", { text: "Return to this open checkout tab so your payment confirms automatically." });
      var stepsEl = h("ol", { className: "buy-steps", "data-kasgate-buy-steps": "" }, [step1, step2]);
      var copyAddrBtn = h("button", { className: "btn secondary", type: "button", "data-kasgate-buy-copy-address": "", text: "Copy payment address", onclick: function () {
        var ctx = getContext();
        if (ctx && ctx.address) copyText(ctx.address, copyAddrBtn);
      } });
      var copyAmtBtn = h("button", { className: "btn secondary", type: "button", "data-kasgate-buy-copy-amount": "", text: "Copy exact KAS amount", onclick: function () {
        var ctx = getContext();
        if (ctx && ctx.amount) copyText(ctx.amount, copyAmtBtn);
      } });
      var ctaHref = IS_MAINNET ? buildBuyKasHref(price.amount) : TESTNET_FAUCET_URL;
      var ctaText = IS_MAINNET ? "Buy KAS with card" : "Get free Testnet KAS";
      var ctaLink = h("a", { className: "btn primary", href: ctaHref, target: "_blank", rel: "noopener noreferrer", "data-kasgate-buy-kas-cta": "", text: ctaText });
      ctaLink.addEventListener("click", function (e) { openExternalSafely(ctaHref, e); });
      var testnetNote = !IS_MAINNET ? h("div", { className: "sub", style: "margin-top:8px", "data-kasgate-testnet-onramp-note": "", text: TESTNET_ONRAMP_NOTE }) : null;
      var panel = h("div", { className: "coll-body", hidden: "hidden", "data-kasgate-buy-kas-panel": "" }, [
        stepsEl,
        h("div", { className: "copy-grid" }, [copyAddrBtn, copyAmtBtn]),
        h("div", { className: "stack", style: "margin-top:10px" }, [ctaLink]),
        testnetNote
      ]);
      toggle.addEventListener("click", function () {
        open = !open;
        toggle.setAttribute("aria-expanded", open ? "true" : "false");
        setHidden(panel, !open);
      });
      var card = h("div", { className: "card", "data-kasgate-buy-kas-card": "" }, [toggle, panel]);
      card.__setAtomicGuide = function (isAtomic) {
        if (isAtomic) {
          step1.textContent = "Receive KAS in your own Kaspa wallet first so your wallet can send both outputs in one transaction.";
          step2.textContent = "Send both required outputs in one Kaspa transaction and return to this open checkout tab.";
        } else {
          step1.textContent = IS_MAINNET ? "Buy KAS with card and send it to this payment address or your Kaspa wallet." : "Get free Testnet KAS from the faucet and send it to this payment address or your Kaspa wallet.";
          step2.textContent = "Return to this open checkout tab so your payment confirms automatically.";
        }
      };
      return card;
    }

    var directDetailsOpen = false;
    var directDetailsToggle = h("button", { className: "coll-btn", type: "button", "aria-expanded": "false", "data-kasgate-payment-details-toggle": "", text: "Payment details" });
    var directDetailsBody = h("div", { className: "coll-body", hidden: "hidden", "data-kasgate-payment-details": "" }, [
      h("div", { className: "row" }, [h("span", { className: "k", text: "Sompi" }), detailsSompiEl]),
      h("div", { className: "row" }, [h("span", { className: "k", text: "Locked rate" }), rateEl]),
      h("div", { className: "row" }, [h("span", { className: "k", text: "Settlement rail" }), h("span", { className: "v" }, [h("span", { className: "badge rail", text: rail.badge })])]),
      h("div", { className: "row" }, [h("span", { className: "k", text: "Network" }), h("span", { className: "v", text: NET_NAME })]),
      h("div", { className: "row" }, [h("span", { className: "k", text: "Outputs" }), h("span", { className: "v", "data-kasgate-output-note": "", text: "Single output straight to merchant address" })]),
      h("div", { className: "row", style: "display:block" }, [
        h("span", { className: "k", text: rail.direct ? "Merchant KAS address" : "Merchant payout address (" + rail.label + ")" }),
        h("div", { className: "mono", style: "margin-top:4px", text: address || "Not configured" })
      ]),
      h("div", { style: "margin-top:8px" }, [
        h("div", { className: "k", style: "font-size:13px", text: "Send " + NET_TAG + "KAS to this deposit address" }),
        h("div", { className: "addr" }, [depositEl, depositCopy])
      ]),
      lockCard,
      directFees.el
    ]);
    function setDirectDetailsOpen(next) {
      directDetailsOpen = !!next;
      directDetailsToggle.setAttribute("aria-expanded", directDetailsOpen ? "true" : "false");
      setHidden(directDetailsBody, !directDetailsOpen);
    }
    directDetailsToggle.addEventListener("click", function () { setDirectDetailsOpen(!directDetailsOpen); });
    var directDetailsCard = h("div", { className: "card", "data-kasgate-payment-details-card": "" }, [directDetailsToggle, directDetailsBody]);
    var directBuyKasCard = makeBuyKasCard(function () {
      return { address: st.session && st.session.deposit_address ? st.session.deposit_address : "", amount: directExactKas };
    });

    var stableBuyKasCard = makeBuyKasCard(function () {
      return { address: sc.settlement ? sc.settlement.swap_deposit_address : "", amount: sc.o1Kas || "" };
    });
    if (stableBuyKasCard) stableWrap.appendChild(stableBuyKasCard);

    var sheetEl = h("div", { className: "sheet", role: "dialog", "aria-modal": "true", "aria-label": "KasGate Pay checkout" }, [
      h("div", { className: "grab", "aria-hidden": "true" }),
      h("div", { className: "head" }, [h("div", { className: "brand" }, [kasgateMark(26), h("span", { text: "KasGate Pay" }), modeBadge]), closeBtn]),
      h("div", { className: "card", "data-kasgate-hero": "" }, [
        h("div", { className: "hero-top" }, [
          h("span", { className: "hero-merch", "data-kasgate-merchant-name": "", text: merchant }),
          heroCountdownEl
        ]),
        h("div", { text: item, style: "font-weight:600;font-size:15px;margin-top:4px;overflow-wrap:anywhere" }),
        h("div", { className: "hero-total", "data-kasgate-usd-total": "", "data-kasgate-fiat-total": "", text: fiatDisplay }),
        kasEl,
        orderLine
      ]),
      railCard,
      directWrap = h("div", { "data-kasgate-direct": "" }, [
      walletCard,
      directBuyKasCard,
      directDetailsCard,
      h("div", { className: "card" }, [stepList, statusEl, payoutEl]),
      h("div", { className: "stack" }, [simulateBtn, retryBtn]),
      txCard
      ]),
      stableWrap,
      itemizedCard,
      receiptCard,
      h("div", { className: "foot" }, [kasgateLockup(), h("div", { text: IS_MAINNET ? "Kaspa mainnet: real KAS. Send the exact amount shown. Non-custodial: KAS settles on L1; stablecoin swaps pay the merchant directly." : "Kaspa testnet-10 only. Test KAS has no value; no real funds move. Non-custodial: KAS settles on L1; stablecoin swaps pay the merchant directly."  })])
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
      if (st.rateExpired && !st.settling) on = false;
      var simOk = !st.settling && (st.mode === "demo" || (st.mode === "live" && st.session && st.session.demo === true));
      if (simOk) simulateBtn.removeAttribute("hidden"); else simulateBtn.setAttribute("hidden", "hidden");
      if (on) { simulateBtn.removeAttribute("disabled"); txBtn.removeAttribute("disabled"); }
      else { simulateBtn.setAttribute("disabled", "disabled"); txBtn.setAttribute("disabled", "disabled"); }
    }
    function showQuote(s, label) {
      var gross = sompiOf(s.quoted_sompi);
      kasEl.textContent = formatKas(String(s.quoted_sompi)) + " (" + label + ")";
      detailsSompiEl.textContent = gross !== null ? groupInt(gross) + " sompi" : String(s.quoted_sompi) + " sompi";
      rateEl.textContent = "1 KAS = $" + String(s.kas_usd_rate).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1") + (s.kas_usd_rate_source === "fallback" ? " (fallback rate)" : "");
      depositEl.textContent = s.deposit_address;
      var shownFiat = s.fiat_currency && s.fiat_amount ? formatFiat(s.fiat_amount, s.fiat_currency) : fiatDisplay;
      lockedEl.textContent = shownFiat + (rail.direct ? " = " + formatKas(String(s.quoted_sompi)) : currency === "USD" ? " \u2192 " + price.amount + " " + asset + " (1:1)" : " (" + formatKas(String(s.quoted_sompi)) + ")");
      renderDirectFees(s);
      renderWallet(s);
    }
    function lockExpiry(s) {
      return typeof s.rate_expires_at === "string" && isFinite(Date.parse(s.rate_expires_at)) ? s.rate_expires_at : s.expires_at;
    }
    function stopTick() { if (st.tick) { clearInterval(st.tick); st.tick = null; } }
    /** 1-second rate-lock countdown; at 00:00 the quote can no longer be paid and must be refreshed. */
    function tick() {
      var s = st.session;
      if (!alive() || !s) return;
      if (s.status === "settled") {
        countdownEl.textContent = "Locked";
        heroCountdownEl.textContent = "Paid";
        lockMsg.textContent = "Settled at the locked rate.";
        lockMsg.className = "msg ok";
        refreshBtn.setAttribute("hidden", "hidden");
        stopTick();
        return;
      }
      var t = Date.parse(lockExpiry(s));
      if (!isFinite(t)) { countdownEl.textContent = "--:--"; heroCountdownEl.textContent = "--:--"; return; }
      var left = Math.max(0, Math.ceil((t - Date.now()) / 1000));
      var cdText = formatCountdown(left);
      countdownEl.textContent = cdText;
      heroCountdownEl.textContent = cdText;
      if (left > 0) {
        if (!lockMsg.textContent) { lockMsg.textContent = "Pay before the timer ends to keep this KAS amount."; lockMsg.className = "msg note"; }
        return;
      }
      st.rateExpired = true;
      stopTick();
      setDirectDetailsOpen(true);
      lockMsg.textContent = "Rate lock expired. Refresh quote to continue.";
      lockMsg.className = "msg err";
      refreshBtn.removeAttribute("hidden");
      enableActions(false);
      setStatus("Rate lock expired. Refresh quote to continue.", "err");
    }
    function startTick() {
      if (st.tick || st.rateExpired) return;
      tick();
      if (!st.rateExpired && st.session && st.session.status !== "settled") st.tick = setInterval(tick, 1000);
    }
    function kvRow(k, v, extra) {
      return h("div", { className: "row" }, [h("span", { className: "kw", text: k }), h("span", { className: "vw", text: v }, extra || null)]);
    }
    function kvBlock(k, v, badge) {
      return h("div", { className: "row", style: "display:block" }, [
        h("span", { className: "k", text: k }), badge || null,
        h("div", { className: "mono", style: "margin-top:4px", text: v })
      ]);
    }
    function centsText(cents) {
      var whole = Math.floor(cents / 100), frac = String(cents % 100);
      return "$" + String(whole).replace(/\B(?=(\d{3})+(?!\d))/g, ",") + "." + (frac.length < 2 ? "0" + frac : frac);
    }
    function receiptKas(v, sompi) {
      var n = null;
      if (typeof sompi === "string" && /^[0-9]+$/.test(sompi)) n = BigInt(sompi);
      else if (typeof sompi === "number" && Number.isSafeInteger(sompi) && sompi >= 0) n = BigInt(sompi);
      else if (typeof v === "string" && /^[0-9]+(?:\.[0-9]{1,8})?$/.test(v)) {
        var parts = v.split(".");
        n = BigInt(parts[0]) * BigInt(100000000) + BigInt(((parts[1] || "") + "00000000").slice(0, 8));
      }
      if (n === null) return String(v) + " KAS";
      var digits = n.toString();
      while (digits.length < 9) digits = "0" + digits;
      return digits.slice(0, digits.length - 8).replace(/\B(?=(\d{3})+(?!\d))/g, ",") + "." + digits.slice(digits.length - 8) + " KAS";
    }
    function showItemized(s, signed) {
      var r = buildItemized(s);
      if (!r) return;
      st.itemized = r;
      st.itemizedRaw = rawItemized(s);
      itemizedCopy.hidden = !st.itemizedRaw;
      itemizedDownload.hidden = !st.itemizedRaw;
      while (itemizedBody.firstChild) itemizedBody.removeChild(itemizedBody.firstChild);
      var rows = [kvBlock("Receipt ID", r.receipt_id || "Not issued (local demo)")];
      if (r.order_id) rows.push(kvRow("Order ID", r.order_id));
      if (r.invoice_id) rows.push(kvRow("Invoice ID", r.invoice_id));
      for (var i = 0; i < r.line_items.length; i++) {
        var li = r.line_items[i];
        rows.push(kvRow(li.quantity + " \u00d7 " + clip(li.name, 80) + (li.sku ? " \u00b7 " + li.sku : ""), /^(0|[1-9][0-9]*)\.[0-9]{2}$/.test(li.unit_usd) ? centsText((Number(li.unit_usd.split(".")[0]) * 100 + Number(li.unit_usd.split(".")[1])) * li.quantity) : "\u2014"));
      }
      rows.push(kvRow("Gross", "$" + r.gross_usd + " USD"));
      var rawAmounts = st.itemizedRaw || {};
      rows.push(kvRow("Paid in KAS", receiptKas(r.kas_amount, rawAmounts.gross_sompi)));
      rows.push(kvRow("Spot rate", "1 KAS = $" + r.kas_usd_rate.replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1")));
      rows.push(kvRow("Platform fee", receiptKas(r.platform_fee_kas, rawAmounts.platform_fee_sompi)));
      rows.push(kvRow("Net settlement", receiptKas(r.net_settlement_kas, rawAmounts.net_settlement_sompi)));
      rows.push(kvBlock("L1 kas_tx_id", r.kas_tx_id || "\u2014"));
      rows.push(kvBlock("Settlement hash" + (r.settlement_asset ? " (" + r.settlement_asset + " " + r.settlement_chain + ")" : ""), r.settlement_tx_hash || "\u2014",
        r.tn10_sandbox ? h("span", { className: "badge sbx", "data-kasgate-sandbox-badge": "", text: "tn10_sandbox" }) : null));
      rows.push(kvBlock("Signature proof", r.proof.signed ? r.proof.signature : "Unsigned (no gateway signature)"));
      if (r.proof.key_id) rows.push(kvBlock("Signing key_id", r.proof.key_id));
      for (var j = 0; j < rows.length; j++) itemizedBody.appendChild(rows[j]);
      itemizedNote.textContent = signed
        ? "Signed by the KasGate gateway. Verify the signature server-side before fulfilling."
        : "Local demo receipt: unsigned and not from the gateway. Never fulfil an order from it.";
      itemizedCard.removeAttribute("hidden");
      var detail = { session_id: r.session_id, itemized_receipt: JSON.parse(canonical(r)), raw_itemized_receipt: st.itemizedRaw ? JSON.parse(JSON.stringify(st.itemizedRaw)) : null };
      if (!signed) detail.demo = true;
      try { window.dispatchEvent(new CustomEvent(ITEMIZED_EVENT, { detail: detail })); } catch (e) { /* ignore */ }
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
      setStatus("Paid. Your receipt is ready.", "ok");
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
      setStatus(s.settlement_kind === "sandbox_simulated" ? "Payment confirmed on Kaspa (simulated testnet payment)." : "Payment confirmed on " + NET_NAME + ".");
      later(function () {
        setStep(2);
        payoutEl.textContent = describePayout(s.payout);
        setStatus(rail.direct ? "KAS settled directly to the merchant." : "Settling " + asset + " to the merchant.");
        later(function () {
          if (s.receipt && typeof s.receipt === "object") issueReceipt(s.receipt);
          else { setStep(3); setStatus("Paid. This gateway does not issue signed receipts yet.", "ok"); }
          var signedReceipt = st.mode === "live" && !!s.receipt && s.receipt.demo !== true && typeof s.receipt.gateway_signature === "string" && HEX128.test(s.receipt.gateway_signature);
          showItemized(s, signedReceipt);
        }, 600);
      }, 600);
    }
    function checkExpiry(s) {
      var t = Date.parse(s.expires_at);
      if (s.status === "pending" && isFinite(t) && Date.now() >= t) {
        stopPolling();
        stopTick();
        st.rateExpired = true;
        enableActions(false);
        countdownEl.textContent = formatCountdown(0);
        lockMsg.textContent = "Rate lock expired. Refresh quote";
        lockMsg.className = "msg err";
        refreshBtn.removeAttribute("hidden");
        setStatus("This quote expired. Refresh the quote to start a new checkout.", "err");
        return true;
      }
      return false;
    }
    function applySession(s) {
      if (!alive() || !checkSession(s, { amount: price.amount, currency: currency, settlement: railId, address: address, orderId: orderId, invoiceId: invoiceId, sessionId: st.session ? st.session.session_id : "" })) return;
      st.session = s;
      showQuote(s, st.mode === "demo" ? "demo quote" : "live quote");
      if (kusdtCheckout) { renderKusdt(s); if (kusdtView !== "other") setKusdtView("kusdt"); }
      if (s.status === "settled") { tick(); if (st.sc && st.sc.settlement) { stopPolling(); return; } animateSettled(s); }
      else { startTick(); checkExpiry(s); }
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
        settlement_kind: null, txid: null, payout: null, receipt: null,
        order_id: orderId || null, invoice_id: invoiceId || null, line_items: lineItems ? lineItems.items : null,
        rate_locked_at: now.toISOString(), rate_expires_at: new Date(now.getTime() + 900000).toISOString(), rate_lock_seconds: 900,
        reconciliation_status: "pending", receipt_id: null, itemized_receipt: null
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
      settled.reconciliation_status = rail.direct ? "reconciled" : "stablecoin_settled";
      later(function () { applySession(settled); }, 500);
    }
    function confirmLive(body) {
      enableActions(false);
      setStatus("Submitting to KasGate Pay\u2026");
      api("/api/pay/sessions/" + encodeURIComponent(st.session.session_id) + "/confirm", "POST", body).then(function (res) {
        if (!alive()) return;
        if (res.ok && checkSession(res.data, { amount: price.amount, settlement: railId, address: address, orderId: orderId, invoiceId: invoiceId, sessionId: st.session.session_id })) applySession(res.data);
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
        txMsg.textContent = "A " + NET_TAG + "txid is exactly 64 lowercase hex characters (0-9, a-f).";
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

    // ---- direct kUSDT (KCC-20) on Kaspa testnet-10: no kaspa: QR code, kUSDT Wallet when injected, manual txid fallback ----
    var kusdtView = "kas";
    var kuAddr = h("div", { className: "mono", style: "margin-top:4px;overflow-wrap:anywhere", "data-kasgate-kusdt-address": "", text: address });
    var kuAmount = h("div", { className: "mono", style: "margin-top:4px", "data-kasgate-kusdt-amount": "", text: price.amount });
    var kuCovenant = h("div", { className: "mono", style: "margin-top:4px;overflow-wrap:anywhere", "data-kasgate-kusdt-covenant": "", text: KUSDT_COVENANT_ID });
    function kuCopy(value, label) { return h("button", { className: "link", type: "button", text: "Copy", "aria-label": label, onclick: function (ev) { copyText(typeof value === "function" ? value() : value, ev.currentTarget || ev.target); } }); }
    function kusdtProvider() { var p = window.kusdt; return p && typeof p === "object" && (typeof p.request === "function" || typeof p.kusdt_send === "function") ? p : null; }
    function kusdtUnits(decimal) {
      var m = /^(\d+)(?:\.(\d{1,6}))?$/.exec(String(decimal));
      if (!m) return null;
      return BigInt(m[1]) * BigInt(1000000) + BigInt((m[2] || "").padEnd(6, "0"));
    }
    function kusdtDecimal(units) { var w = units / BigInt(1000000), f = (units % BigInt(1000000)).toString(); while (f.length < 6) f = "0" + f; return w.toString() + "." + f; }
    function kusdtDetails(s) {
      var block = s && s.kusdt_settlement && typeof s.kusdt_settlement === "object" ? s.kusdt_settlement : {};
      var addr = [block.merchant_address, block.address, s && s.settlement_address, s && s.deposit_address, address].filter(function (v) { return typeof v === "string" && validateAddress("kas:kaspa", v.trim()); })[0] || "";
      var sess = s && typeof s === "object" ? s : {};
      var decimalsList = [block.token_decimals, sess.token_decimals, block.decimals];
      for (var di = 0; di < decimalsList.length; di++) {
        if (decimalsList[di] !== undefined && decimalsList[di] !== null && decimalsList[di] !== 6) return null;
      }
      function unitsOf(v) {
        if (typeof v === "number" && isFinite(v) && Math.floor(v) === v && v > 0 && v <= Number.MAX_SAFE_INTEGER) return BigInt(v);
        if (typeof v === "string" && /^[1-9]\d{0,18}$/.test(v)) return BigInt(v);
        return null;
      }
      var explicitUnits = [block.amount_units, sess.amount_token_units, sess.kusdt_amount_units, sess.amount_units];
      for (var ui = 0; ui < explicitUnits.length; ui++) {
        if (explicitUnits[ui] !== undefined && explicitUnits[ui] !== null && unitsOf(explicitUnits[ui]) === null) return null;
      }
      var units = unitsOf(block.amount_units);
      if (units === null) units = unitsOf(sess.amount_token_units);
      if (units === null) units = unitsOf(sess.kusdt_amount_units);
      if (units === null) units = unitsOf(sess.amount_units);
      if (units === null && typeof block.amount === "string") units = kusdtUnits(block.amount);
      if (units === null) units = kusdtUnits(price.amount);
      var covList = [block.covenant_id, sess.covenant_id];
      for (var ci = 0; ci < covList.length; ci++) {
        var rawCov = covList[ci];
        if (rawCov !== undefined && rawCov !== null && (typeof rawCov !== "string" || rawCov.trim().toLowerCase() !== KUSDT_COVENANT_ID)) return null;
      }
      if (!addr || units === null || units < BigInt(1) || units > BigInt("1000000000000000000")) return null;
      return { address: addr.trim(), amount: kusdtDecimal(units), units: units.toString() };
    }
    var kuWalletMsg = h("div", { className: "msg note", role: "status", "aria-live": "polite", "data-kasgate-kusdt-wallet-msg": "" });
    var kuWalletBtn = h("button", { className: "btn primary", type: "button", hidden: "hidden", "data-kasgate-kusdt-wallet": "", text: "Pay with kUSDT Wallet", onclick: function () { payWithKusdtWallet(); } });
    var kuNote = h("div", { className: "msg note", "data-kasgate-kusdt-note": "", text: "Paying straight from a browser extension needs kUSDT Wallet on Testnet 10. With any other wallet, send the exact amount below from your wallet, then paste the transaction ID. There is no QR code for kUSDT payments." });
    var kuTxInput = h("input", { id: "kgp-kusdt-txid", type: "text", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "80", placeholder: "64 character Testnet 10 transaction ID", "data-kasgate-kusdt-txid": "" });
    var kuTxBtn = h("button", { className: "btn secondary", type: "button", text: "Submit transaction ID", "data-kasgate-kusdt-submit": "", onclick: function () { submitKusdtTxid(kuTxInput.value); } });
    var kuTxMsg = h("div", { className: "msg", role: "status", "aria-live": "polite", "data-kasgate-kusdt-msg": "" });
    function kuRow(label, valueEl, copyBtn) { return h("div", { className: "row", style: "display:block" }, [h("span", { className: "k", text: label }), valueEl, h("div", { style: "margin-top:4px" }, [copyBtn])]); }
    var kusdtCard = h("div", { className: "card", hidden: "hidden", "data-kasgate-kusdt": "", "data-kasgate-kusdt-qr": "none" }, [
      h("div", { className: "row" }, [h("strong", { text: "Pay with kUSDT on Kaspa L1" }), h("span", { className: "badge tn", text: "Testnet 10 experimental" })]),
      h("div", { className: "sub", style: "margin-top:6px", text: "Direct Kaspa L1 settlement in kUSDT through a KCC-20 covenant, with 6 decimals and no cross chain swap." }),
      kuRow("Merchant address (Testnet 10)", kuAddr, kuCopy(function () { return kuAddr.textContent; }, "Copy merchant address")),
      kuRow("Exact amount (kUSDT, 6 decimals)", kuAmount, kuCopy(function () { return kuAmount.textContent; }, "Copy kUSDT amount")),
      kuRow("kUSDT covenant id (Testnet 10)", kuCovenant, kuCopy(KUSDT_COVENANT_ID, "Copy covenant id")),
      kuWalletBtn,
      kuWalletMsg,
      kuNote,
      h("div", { className: "field", style: "margin-top:8px" }, [h("label", { for: "kgp-kusdt-txid", text: "Already paid? Paste your Testnet 10 transaction ID" }), kuTxInput]),
      kuTxBtn,
      kuTxMsg
    ]);
    if (railCard.parentNode) railCard.parentNode.insertBefore(kusdtCard, railCard.nextSibling);
    function renderKusdt(s) {
      var d = kusdtDetails(s);
      if (!d) {
        kuAddr.textContent = "Not available"; kuAmount.textContent = "Not available";
        kuTxMsg.textContent = "The kUSDT payment details for this order are not available yet. Do not send any payment until the merchant address and exact amount are shown.";
        kuTxMsg.className = "msg err";
        kuWalletBtn.setAttribute("hidden", "hidden");
        return;
      }
      kuAddr.textContent = d.address;
      kuAmount.textContent = d.amount;
      if (kusdtProvider()) kuWalletBtn.removeAttribute("hidden"); else kuWalletBtn.setAttribute("hidden", "hidden");
    }
    function setKusdtView(view) {
      kusdtView = view;
      var showK = view === "kusdt" && kusdtCheckout;
      if (showK) kusdtCard.removeAttribute("hidden"); else kusdtCard.setAttribute("hidden", "hidden");
      if (showK) { directWrap.setAttribute("hidden", "hidden"); stableWrap.setAttribute("hidden", "hidden"); }
      else if (sc.rail === "direct:kas") { directWrap.removeAttribute("hidden"); stableWrap.setAttribute("hidden", "hidden"); }
      if (railBtns["kusdt:kaspa"] && KUSDT_ENABLED) railBtns["kusdt:kaspa"].setAttribute("aria-checked", showK ? "true" : "false");
      if (showK) for (var k in railBtns) if (hasOwn(railBtns, k) && k !== "kusdt:kaspa") railBtns[k].setAttribute("aria-checked", "false");
    }
    function selectKusdt() {
      if (!KUSDT_ENABLED || st.receipt || st.settling) return;
      if (!kusdtCheckout) {
        railNote.textContent = "kUSDT on Kaspa L1 is available when this merchant set the checkout to settle in kUSDT.";
        return;
      }
      setKusdtView("kusdt");
    }
    function kusdtWalletError(err) {
      var code = err && typeof err === "object" ? err.code : null;
      if (code === 4001) return "The kUSDT payment was cancelled in kUSDT Wallet. Nothing was sent.";
      if (code === 4200) return "This wallet does not support sending kUSDT. Send the exact amount from your wallet, then paste the transaction ID.";
      if (code === 4100) return "kUSDT Wallet is locked or has not connected this site. Unlock it and try again.";
      if (err && err.kusdtMessage) return err.kusdtMessage;
      return "kUSDT Wallet could not complete the payment. Try again, or send the exact amount from your wallet and paste the transaction ID.";
    }
    function kusdtRefuse(message) { var e = new Error(message); e.kusdtMessage = message; return e; }
    function payWithKusdtWallet() {
      if (!KUSDT_ENABLED || !kusdtCheckout || !st.session || st.receipt || st.settling) return;
      var p = kusdtProvider();
      var d = kusdtDetails(st.session);
      if (!p || !d) return;
      kuWalletBtn.setAttribute("disabled", "disabled");
      kuWalletMsg.className = "msg note";
      kuWalletMsg.textContent = "Waiting for kUSDT Wallet\u2026";
      var chain = Promise.resolve();
      if (typeof p.request === "function") {
        chain = p.request({ method: "kaspa_getNetwork" }).then(function (n) {
          if (n !== "testnet-10") throw kusdtRefuse("kUSDT Wallet is not on Kaspa Testnet 10. Switch it to Testnet 10 and try again.");
          return p.request({ method: "kaspa_requestAccounts" });
        }).then(function () { return p.request({ method: "kaspa_getNetwork" }); }).then(function (n) {
          if (n !== "testnet-10") throw kusdtRefuse("kUSDT Wallet is not on Kaspa Testnet 10. Switch it to Testnet 10 and try again.");
        });
      }
      if (typeof p.request !== "function") {
        // Fallback wallets that only expose kusdt_send must still prove they are on Testnet 10 before anything is sent.
        chain = Promise.resolve().then(function () {
          if (typeof p.kaspa_getNetwork === "function") return p.kaspa_getNetwork();
          if (typeof p.getNetwork === "function") return p.getNetwork();
          throw kusdtRefuse("kUSDT Wallet did not report its network, so nothing was sent. Send the exact amount from your wallet, then paste the transaction ID.");
        }).then(function (n) {
          if (n !== "testnet-10") throw kusdtRefuse("kUSDT Wallet is not on Kaspa Testnet 10. Switch it to Testnet 10 and try again.");
        });
      }
      chain.then(function () {
        return typeof p.request === "function" ? p.request({ method: "kusdt_send", params: { to: d.address, amount: d.units } }) : p.kusdt_send({ to: d.address, amount: d.units });
      }).then(function (res) {
        if (!alive()) return;
        var txid = typeof res === "string" ? res : res && typeof res === "object" ? res.txid : null;
        txid = typeof txid === "string" ? txid.trim().toLowerCase() : "";
        if (!/^[0-9a-f]{64}$/.test(txid)) throw kusdtRefuse("kUSDT Wallet did not return a transaction ID. If the payment was sent, paste the transaction ID below.");
        kuWalletMsg.className = "msg ok";
        kuWalletMsg.textContent = "kUSDT payment sent. Confirming on Kaspa Testnet 10 now.";
        kuTxInput.value = txid;
        submitKusdtTxid(txid);
      }).catch(function (err) {
        if (!alive()) return;
        kuWalletMsg.className = "msg err";
        kuWalletMsg.textContent = kusdtWalletError(err);
      }).then(function () { if (alive()) kuWalletBtn.removeAttribute("disabled"); });
    }
    function submitKusdtTxid(value) {
      if (!kusdtCheckout || !st.session || st.receipt || st.settling) return;
      var txid = typeof value === "string" ? value.trim().toLowerCase() : "";
      if (!/^[0-9a-f]{64}$/.test(txid)) {
        kuTxMsg.textContent = "A transaction ID is exactly 64 hexadecimal characters (0 to 9, a to f).";
        kuTxMsg.className = "msg err";
        return;
      }
      if (st.mode !== "live") {
        kuTxMsg.textContent = "This is a local demo, so the transaction ID was not checked on Kaspa.";
        kuTxMsg.className = "msg note";
        return;
      }
      kuTxBtn.setAttribute("disabled", "disabled");
      kuTxMsg.textContent = "Checking the kUSDT transfer on Kaspa Testnet 10\u2026";
      kuTxMsg.className = "msg note";
      api("/api/pay/sessions/" + encodeURIComponent(st.session.session_id) + "/confirm", "POST", { txid: txid }).then(function (res) {
        if (!alive()) return;
        kuTxBtn.removeAttribute("disabled");
        if (res.ok && checkSession(res.data, { amount: price.amount, settlement: railId, address: address, orderId: orderId, invoiceId: invoiceId, sessionId: st.session.session_id })) {
          kuTxMsg.textContent = "Transaction ID submitted. Checking the kUSDT transfer on Kaspa Testnet 10 now.";
          kuTxMsg.className = "msg ok";
          applySession(res.data);
        } else {
          kuTxMsg.textContent = errorText(res, "Could not verify that transaction yet. Wait a moment and try again.");
          kuTxMsg.className = "msg err";
        }
      }, function () {
        if (!alive()) return;
        kuTxBtn.removeAttribute("disabled");
        kuTxMsg.textContent = "KasGate Pay is unreachable right now. Try again.";
        kuTxMsg.className = "msg err";
      });
    }

    // ---- stablecoin flow (Wave 4C) ----
    function scSet(text, kind) { scMsg.textContent = text; scMsg.className = "msg " + (kind || "note"); }
    function sandboxOk() { return st.mode === "demo" || (!!st.session && st.session.demo === true); }
    function selectRail(id) {
      if (!hasOwn(STABLE_RAILS, id) || id === sc.rail || st.receipt || st.settling) return;
      if (railBtns[id] && railBtns[id].getAttribute("data-kasgate-rail-status") === "coming_soon") return;
      if (STABLE_RAILS[id].stable && stableUnavailable()) { renderRailAvailability(); return; }
      if (sc.settlement) { scSet("A " + STABLE_RAILS[sc.rail].label + " settlement is already open. Close and reopen the checkout to change rail.", "err"); return; }
      sc.rail = id;
      if (kusdtCheckout) { kusdtView = "other"; kusdtCard.setAttribute("hidden", "hidden"); if (railBtns["kusdt:kaspa"]) railBtns["kusdt:kaspa"].setAttribute("aria-checked", "false"); }
      for (var k in railBtns) if (hasOwn(railBtns, k)) railBtns[k].setAttribute("aria-checked", k === id ? "true" : "false");
      if (!STABLE_RAILS[id].stable) { directWrap.removeAttribute("hidden"); stableWrap.setAttribute("hidden", "hidden"); return; }
      directWrap.setAttribute("hidden", "hidden");
      stableWrap.removeAttribute("hidden");
      sc.quote = null;
      breakdownCard.setAttribute("hidden", "hidden");
      scFees.el.setAttribute("hidden", "hidden");
      lockBtn.setAttribute("hidden", "hidden");
      quoteBtn.removeAttribute("hidden");
      if (sc.tick) { clearInterval(sc.tick); sc.tick = null; }
      scSet("", "note");
      renderStableRail();
      loadStableConfig();
    }
    function stableUnavailable() { return !stableEndpointConnected() && !(wantDemo || sandboxOk()); }
    function renderRailAvailability() {
      var off = stableUnavailable();
      for (var k in railBtns) {
        if (!hasOwn(railBtns, k) || !hasOwn(STABLE_RAILS, k) || !STABLE_RAILS[k].stable) continue;
        if (off) { railBtns[k].setAttribute("disabled", "disabled"); railBtns[k].setAttribute("aria-disabled", "true"); }
        else { railBtns[k].removeAttribute("disabled"); railBtns[k].removeAttribute("aria-disabled"); }
      }
      railNote.textContent = off ? NO_STABLE_ENDPOINT : "";
    }
    function stableBlocked() {
      var r = STABLE_RAILS[sc.rail];
      if (stableUnavailable()) return NO_STABLE_ENDPOINT;
      if (!stablePayoutOk(sc.rail, payoutFor(sc.rail))) return "The merchant has not configured a valid " + r.label + " payout address, so this rail is unavailable. Pay with Direct KAS.";
      if (centsOverCap(price.cents, sc.caps.checkout)) return "Stablecoin checkout is capped at " + capText(sc.caps.checkout) + " per checkout. Pay with Direct KAS instead.";
      if (sc.cfg && !sc.cfg.enabled && !sandboxOk()) return "Stablecoin settlement is not enabled on this gateway yet. Pay with Direct KAS.";
      if (sc.cfg && sc.cfg.rails.indexOf(sc.rail) < 0 && !sandboxOk()) return r.label + " is not enabled on this gateway.";
      return "";
    }
    function renderStableRail() {
      var r = STABLE_RAILS[sc.rail];
      capsEl.textContent = betaText(sc.caps);
      scReceives.textContent = "Merchant receives exactly $" + price.amount + " " + r.asset + " on " + r.chain + ".";
      scPayoutLabel.textContent = "Merchant payout address (" + r.label + ")";
      scPayoutEl.textContent = payoutFor(sc.rail) || "Not configured";
      var blocked = stableBlocked();
      if (blocked) { quoteBtn.setAttribute("disabled", "disabled"); scSet(blocked, "err"); }
      else if (!sc.busy) { quoteBtn.removeAttribute("disabled"); if (scMsg.className.indexOf("err") >= 0) scSet("", "note"); }
    }
    function loadStableConfig() {
      if (sc.cfgState !== "idle") return;
      sc.cfgState = "loading";
      stableApi("/config", "GET").then(function (res) {
        if (!alive()) return;
        var c = res.ok ? checkStableConfig(res.data) : null;
        if (c && c.network && c.network !== NETWORK) c = null;
        sc.cfgState = c ? "ok" : "failed";
        if (c) {
          sc.cfg = c; sc.caps = c.caps; sc.feeBps = c.feeBps; sc.feeMin = c.feeMin;
          renderFeeTitle();
          if (!sc.sim) scModeEl.textContent = (c.mode === "mock" ? "MockSwapProvider" : "Live swap provider") + " \u00b7 " + NET_SHORT;
        }
        if (STABLE_RAILS[sc.rail].stable && !sc.settlement) renderStableRail();
      }, function () { if (alive()) { sc.cfgState = "failed"; if (STABLE_RAILS[sc.rail].stable && !sc.settlement) renderStableRail(); } });
    }
    function setBusy(on) {
      sc.busy = on;
      if (on) { quoteBtn.setAttribute("disabled", "disabled"); lockBtn.setAttribute("disabled", "disabled"); scTxBtn.setAttribute("disabled", "disabled"); }
      else { if (!stableBlocked()) quoteBtn.removeAttribute("disabled"); lockBtn.removeAttribute("disabled"); scTxBtn.removeAttribute("disabled"); }
    }
    function readRefund() {
      var treasury = sc.settlement && sc.settlement.treasury_address ? sc.settlement.treasury_address : sc.quote ? sc.quote.treasury : null;
      var deposit = sc.settlement ? sc.settlement.swap_deposit_address : null;
      var chk = checkRefundAddress(refundInput.value, treasury, deposit);
      if (!chk.ok) {
        refundMsg.textContent = chk.error;
        refundInput.setAttribute("aria-invalid", "true");
        try { refundInput.focus(); } catch (e) { /* ignore */ }
        return null;
      }
      refundMsg.textContent = "";
      refundInput.removeAttribute("aria-invalid");
      return chk.value;
    }
    function showBreakdown(x, f, t, deposit, treasury, validUntil) {
      var pct = (x * BigInt(sc.feeBps) + BigInt(9999)) / BigInt(10000);
      renderFeeTitle();
      sc.o1Kas = sompiToKas(x);
      o1Amt.textContent = sc.o1Kas + " KAS";
      o1AmtCopy.hidden = !deposit;
      o1Sompi.textContent = groupInt(x) + " sompi";
      o2Amt.textContent = sompiToKas(f) + " KAS";
      o2Sompi.textContent = groupInt(f) + " sompi \u00b7 " + (f === BigInt(0) ? "waived" : feePctText() + " of output 1");
      var o2Box = breakdownCard.querySelector("[data-kasgate-output='2']");
      if (o2Box) { if (f === BigInt(0)) o2Box.setAttribute("hidden", "hidden"); else o2Box.removeAttribute("hidden"); }
      o1Addr.textContent = deposit || "Provider deposit address issued when you lock the quote";
      o2Addr.textContent = treasury || "KasGate treasury address issued by the live gateway quote";
      // Prose placeholders wrap at word boundaries; real addresses (no spaces) still break anywhere.
      o1Addr.className = deposit ? "mono" : "mono ph";
      o2Addr.className = treasury ? "mono" : "mono ph";
      o1Copy.hidden = !deposit;
      o2Copy.hidden = !treasury;
      totalAmt.textContent = sompiToKas(t) + " KAS";
      bdTitle.textContent = f === BigInt(0) ? "One transaction, one output" : "One transaction, two outputs";
      // Zero fee: either the testnet-10 launch tier (0 bps) or the 0% under 26.67 KAS waiver (fee below the 0.2 KAS minimum).
      var zeroWhy = sc.feeBps === 0 ? (IS_MAINNET ? "no on-chain KasGate protocol fee" : "no KasGate fee on the testnet-10 launch tier") : "no KasGate fee: 0% under 26.67 KAS";
      scBuyerNote.textContent = (f === BigInt(0) ? "Buyer pays all: send the single swap-deposit output in ONE " + NET_NAME + " transaction (" + zeroWhy + ")." : "Buyer pays all: put BOTH outputs in ONE " + NET_NAME + " transaction.") + " The merchant receives exactly $" + price.amount + " " + STABLE_RAILS[sc.rail].asset + "; the swap spread from the live fixed-rate quote is inside output 1, the Kaspa network fee is paid at cost, and KasGate never holds either output.";
      sc.validUntil = validUntil;
      renderStableFees(x, f);
      breakdownCard.removeAttribute("hidden");
      startStableTick();
    }
    function startStableTick() {
      if (sc.tick) clearInterval(sc.tick);
      sc.tick = null;
      function t() {
        if (!alive()) return;
        var ms = Date.parse(sc.validUntil || "");
        if (!isFinite(ms)) { scExpiry.textContent = "\u2014"; return; }
        if (sc.settlement && (kasReceivedOnL1(sc.settlement) || describeSwap(sc.settlement.status).terminal)) {
          scExpiry.textContent = sc.settlement.buyer_kas_txid ? "Paid" : "Closed";
          if (sc.tick) { clearInterval(sc.tick); sc.tick = null; }
          return;
        }
        var left = Math.max(0, Math.ceil((ms - Date.now()) / 1000));
        var scCdText = formatCountdown(left);
        scExpiry.textContent = scCdText;
        heroCountdownEl.textContent = scCdText;
        if (left === 0) {
          if (sc.tick) { clearInterval(sc.tick); sc.tick = null; }
          scPayCard.setAttribute("hidden", "hidden");
          lockBtn.setAttribute("hidden", "hidden");
          scSet("The fixed-rate quote expired. Close and reopen the checkout for a fresh quote; do not pay this one.", "err");
        }
      }
      t();
      if (scExpiry.textContent !== "Paid" && scExpiry.textContent !== "Closed") sc.tick = setInterval(t, 1000);
    }
    function handleStableFailure(res, stage) {
      var status = res ? res.status : 0;
      var code = errorInfo(res && res.data).code;
      var noAccess = !res || status === 401 || status === 403 || status === 404 || status === 405 || code === "order_not_pending" || code === "order_not_found" || code === "stablecoin_settlement_disabled";
      if (noAccess && sandboxOk() && stage !== "pay") {
        startStableSim(status === 401 || status === 403 ? "stablecoin settlement is opened by the merchant's server, and this sandbox page has no merchant session." : "this sandbox order cannot open a live swap.");
        return;
      }
      var fallback = stage === "quote" ? "Could not get a stablecoin quote." : stage === "open" ? "Could not open the stablecoin settlement." : "The payment was not accepted.";
      if (status === 401) fallback = "Stablecoin settlement must be opened by the merchant (a signed-in KasGate session or the merchant's own server). Pay with Direct KAS.";
      var msg = res ? (status === 401 ? fallback : errorText(res, fallback)) : "KasGate Pay is unreachable right now. Try again.";
      if (stage === "pay") { scTxMsg.textContent = msg; scTxMsg.className = "msg err"; } else scSet(msg, "err");
    }
    function getStableQuote() {
      if (sc.busy || stableBlocked()) return;
      if (!readRefund()) return;
      if (sc.sim) { simStableQuote(); return; }
      if (sandboxOk() && !config.stablecoinExplicit) { startStableSim("this is a Testnet-10 sandbox order, and live swaps only open for real (non-demo) orders."); return; }
      setBusy(true);
      scSet("Requesting a fixed-rate quote\u2026", "note");
      stableApi("/quote", "POST", { settlement_rail: sc.rail, merchant_payout_usd: price.amount }).then(function (res) {
        if (!alive()) return;
        setBusy(false);
        var q = res.ok ? checkStableQuote(res.data, sc.rail, price.amount) : null;
        if (!q) { if (res.ok) scSet("The stablecoin quote did not match this checkout, so it was not shown.", "err"); else handleStableFailure(res, "quote"); return; }
        sc.quote = q;
        if (!readRefund()) return;
        showBreakdown(q.x, q.f, q.t, null, q.treasury, q.validUntil);
        lockBtn.removeAttribute("hidden");
        scSet("Fixed-rate quote from " + swapPartnerLabel(q.provider) + ". Lock it to get the provider deposit address.", "note");
      }, function () { if (alive()) { setBusy(false); handleStableFailure(null, "quote"); } });
    }
    function openStableSettlement() {
      if (sc.busy || sc.settlement) return;
      var refund = readRefund();
      if (!refund) return;
      if (sc.sim) { simStableOpen(refund); return; }
      // Public /pay demo and sandbox sessions can show a live quote, but they have no merchant pay order, so the live
      // settlement route answers 404 (order_not_found). Lock those quotes with the local sandbox simulation instead.
      // Merchant checkouts (not demo, non-sandbox session) keep opening live settlements.
      if (sandboxOk() || wantDemo) { startStableSim("this is a Testnet-10 sandbox checkout, so the quote is locked locally."); return; }
      if (!st.session || st.mode !== "live" || st.session.status !== "pending") {
        if (sandboxOk()) { startStableSim("this checkout session is a local sandbox."); return; }
        scSet("The checkout session is not ready yet. Try again in a moment.", "err");
        return;
      }
      setBusy(true);
      scSet("Locking the quote with the swap provider\u2026", "note");
      var sid = st.session.session_id;
      stableApi("/settlements", "POST", { session_id: sid, settlement_rail: sc.rail, merchant_payout_address: payoutFor(sc.rail), buyer_refund_address: refund }).then(function (res) {
        if (!alive()) return;
        setBusy(false);
        var got = res.ok ? checkStableSettlement(res.data, { sessionId: sid, rail: sc.rail, usd: price.amount }) : null;
        if (!got) { if (res.ok) scSet("The settlement returned by KasGate Pay did not match this checkout, so it was not opened.", "err"); else handleStableFailure(res, "open"); return; }
        if (String(got.buyer_refund_address).toLowerCase() !== refund) { scSet("The settlement's refund address does not match what you entered, so it was not opened.", "err"); return; }
        applyStable(got);
      }, function () { if (alive()) { setBusy(false); handleStableFailure(null, "open"); } });
    }
    function renderSwapStatus(s) {
      var v = describeSwap(s.status, s.provider_status);
      swapBanner.className = "banner " + v.tone;
      bannerTitle.textContent = v.title;
      bannerDetail.textContent = v.detail + (s.error_message && v.terminal && v.status !== "finished" ? " (" + clip(String(s.error_message), 160) + ")" : "");
      var last = swapStepEls.length - 1;
      for (var k = 0; k < swapStepEls.length; k++) {
        var e = swapStepEls[k];
        var done = v.step === 5 || (v.step >= 0 && k < v.step);
        var active = !v.terminal && k === v.step;
        var failed = v.step < 0 && k === last;
        e.li.className = "step" + (done ? " done" : active ? " active" : failed ? " fail" : "");
        e.dot.textContent = done ? "\u2713" : failed ? "!" : String(k + 1);
        if (active) e.li.setAttribute("aria-current", "step"); else e.li.removeAttribute("aria-current");
      }
      scStatusCard.setAttribute("data-status", v.status);
      scStatusCard.setAttribute("data-hold", v.hold ? "true" : "false");
      scStatusCard.removeAttribute("hidden");
      return v;
    }
    function renderHashes(s) {
      while (hashBody.firstChild) hashBody.removeChild(hashBody.firstChild);
      var rows = [
        ["buyer_kas_txid", "Buyer KAS txid", NET_NAME, s.buyer_kas_txid],
        ["swap_order_id", "Swap provider order ID", "", s.swap_order_id],
        ["swap_tx_hash", "Provider deposit (payin) tx", "Kaspa", s.swap_tx_hash],
        ["merchant_stablecoin_tx_hash", "Merchant payout hash", STABLE_RAILS[s.rail].label, s.merchant_stablecoin_tx_hash]
      ];
      for (var k = 0; k < rows.length; k++) {
        (function (r) {
          var val = typeof r[3] === "string" && r[3] ? r[3] : "";
          var acts = val ? copyBtn("Copy " + r[1], function () { return val; }) : h("span", { className: "badge tn", text: "Pending" });
          hashBody.appendChild(h("div", { className: "hash", "data-hash": r[0] }, [
            h("div", { className: "hk" }, [h("span", { text: r[2] ? r[1] + " \u00b7 " + r[2] : r[1] }), acts]),
            h("div", { className: "mono", title: val || undefined, text: val || "\u2014" })
          ]));
        })(rows[k]);
      }
      hashCard.removeAttribute("hidden");
    }
    /** True once the buyer's KAS is detected on Kaspa L1: txid bound, or the swap moved past waiting for payment. */
    function kasReceivedOnL1(s) {
      if (!s) return false;
      if (typeof s.buyer_kas_txid === "string" && /^[0-9a-f]{64}$/i.test(s.buyer_kas_txid)) return true;
      return s.status === "confirming" || s.status === "exchanging" || s.status === "sending";
    }
    function kaspaTxUrl(txid) {
      return (IS_MAINNET ? "https://explorer.kaspa.org/txs/" : "https://tn10.kaspa.stream/txs/") + encodeURIComponent(String(txid).toLowerCase());
    }
    function baseTxUrl(hash) {
      var hx = String(hash).toLowerCase();
      return (IS_MAINNET ? "https://basescan.org/tx/" : "https://sepolia.basescan.org/tx/") + encodeURIComponent(hx.indexOf("0x") === 0 ? hx : "0x" + hx);
    }
    function setHidden(el, on) { if (on) el.setAttribute("hidden", "hidden"); else el.removeAttribute("hidden"); }
    var KAS_RECEIVED_TITLE = "Payment received on Kaspa";
    var KAS_RECEIVED_SUB = "Your KAS payment is confirmed on-chain. USDC is settling to the merchant in the background (about 2 to 3 min). You can safely close this window.";
    /**
     * 1-output USDC checkout only. Buyer-facing view switch: once the KAS payment is on Kaspa L1, replace the payment
     * request (QR, deposit address, countdown, txid fallback) with a confirmed state. Backend status is untouched.
     */
    function renderKasReceived(s, v, f) {
      var oneOutputUsdc = s.rail === "base:usdc" && f === BigInt(0);
      var received = kasReceivedOnL1(s);
      if (received) sc.kasSeen = true;
      var show = oneOutputUsdc && (received || (sc.kasSeen && v.terminal) || (v.status === "finished" && received));
      if (!show) {
        setHidden(kasRecvCard, true);
        setHidden(scTopCard, false);
        setHidden(scSetupCard, false);
        return false;
      }
      var asset = STABLE_RAILS[s.rail].asset;
      var tone = "", icon = "\u2713", pill = "", spinning = true;
      if (v.status === "finished") {
        krTitle.textContent = asset + " settled";
        krSub.textContent = "The merchant received exactly $" + price.amount + " " + asset + " on Base. Your payment is complete.";
        pill = asset + " settled on Base"; tone = "ok"; spinning = false;
      } else if (v.status === "failed" || v.status === "refunded") {
        krTitle.textContent = v.status === "refunded" ? "Payment refunded to you" : "Settlement failed";
        krSub.textContent = v.detail + (s.error_message ? " (" + clip(String(s.error_message), 160) + ")" : "");
        pill = v.title; tone = v.status === "failed" ? "bad" : "warn"; icon = "!"; spinning = false;
      } else if (v.status === "expired") {
        krTitle.textContent = v.title;
        krSub.textContent = v.detail;
        pill = v.title; tone = "warn"; icon = "!"; spinning = false;
      } else {
        krTitle.textContent = KAS_RECEIVED_TITLE;
        if (v.hold) {
          krSub.textContent = "Your KAS payment is confirmed on-chain. " + v.detail + " You can safely close this window.";
          pill = "Background settlement: payment under review"; tone = "hold";
        } else {
          krSub.textContent = KAS_RECEIVED_SUB;
          pill = "Background settlement: " + (v.status === "exchanging" ? "Converting to " + asset : v.status === "sending" ? "Sending " + asset + " to merchant" : "Confirming on Kaspa");
        }
      }
      krIcon.textContent = icon;
      krIcon.className = "krecv-ic" + (tone === "bad" ? " bad" : tone === "warn" ? " warn" : "");
      krPill.className = "krecv-pill" + (tone ? " " + tone : "");
      krPillText.textContent = pill;
      setHidden(krSpin, !spinning);
      var kas = typeof s.buyer_kas_txid === "string" && /^[0-9a-f]{64}$/i.test(s.buyer_kas_txid) ? s.buyer_kas_txid.toLowerCase() : "";
      if (kas) { krKasLink.setAttribute("href", kaspaTxUrl(kas)); krKasHex.textContent = kas; }
      setHidden(krKasRow, !kas);
      var base = v.status === "finished" && typeof s.merchant_stablecoin_tx_hash === "string" && /^(0x)?[0-9a-f]{64}$/i.test(s.merchant_stablecoin_tx_hash) ? s.merchant_stablecoin_tx_hash : "";
      if (base) { krBaseLink.setAttribute("href", baseTxUrl(base)); krBaseHex.textContent = base.toLowerCase().indexOf("0x") === 0 ? base.toLowerCase() : "0x" + base.toLowerCase(); }
      setHidden(krBaseRow, !base);
      kasRecvCard.setAttribute("data-state", v.status === "finished" ? "settled" : v.terminal ? "closed" : "received");
      setHidden(kasRecvCard, false);
      // Leave the payment-request view: no QR, deposit address, countdown or txid fallback, so the buyer never pays twice.
      setHidden(scTopCard, true);
      setHidden(scSetupCard, true);
      setHidden(scFees.el, true);
      setHidden(breakdownCard, true);
      setHidden(scQrWrap, true);
      setHidden(scPayCard, true);
      setHidden(scStatusCard, true);
      setHidden(railCard, true);
      // Keep the confirmed view uncluttered; the settlement hashes return once USDC has settled.
      setHidden(hashCard, v.status !== "finished");
      if (sc.tick) { clearInterval(sc.tick); sc.tick = null; }
      return true;
    }
    function applyStable(s) {
      sc.settlement = s;
      var x = sompiOf(s.swap_input_sompi), f = sompiOf(s.protocol_fee_sompi), t = sompiOf(s.total_buyer_sompi);
      quoteBtn.setAttribute("hidden", "hidden");
      lockBtn.setAttribute("hidden", "hidden");
      refundInput.setAttribute("disabled", "disabled");
      for (var k in railBtns) if (hasOwn(railBtns, k) && k !== s.rail) railBtns[k].setAttribute("disabled", "disabled");
      showBreakdown(x, f, t, s.swap_deposit_address, s.treasury_address || null, s.quote_expires_at);
      var v = renderSwapStatus(s);
      renderHashes(s);
      if (stableBuyKasCard && typeof stableBuyKasCard.__setAtomicGuide === "function") {
        stableBuyKasCard.__setAtomicGuide(f !== null && f > BigInt(0));
      }
      if (!s.buyer_kas_txid && !v.terminal && f === BigInt(0) && kasTestAddr(s.swap_deposit_address)) {
        scQrUri = paymentUri(s.swap_deposit_address, x);
        scQrPlain = qrPayload(s.swap_deposit_address);
        drawQrInto(scQrBox, scQrMode === "amount" ? scQrUri : scQrPlain);
        if (sc.sim) { scUriLink.setAttribute("hidden", "hidden"); }
        else { scUriLink.setAttribute("href", scQrUri); scUriLink.removeAttribute("hidden"); }
        scQrWrap.removeAttribute("hidden");
      } else {
        scQrUri = "";
        scQrPlain = "";
        scQrWrap.setAttribute("hidden", "hidden");
      }
      if (!s.buyer_kas_txid && !v.terminal) scPayCard.removeAttribute("hidden"); else scPayCard.setAttribute("hidden", "hidden");
      var kasView = renderKasReceived(s, v, f);
      if (sc.sim) scSimBtn.removeAttribute("hidden"); else scSimBtn.setAttribute("hidden", "hidden");
      if (v.terminal) {
        if (sc.poll) { clearInterval(sc.poll); sc.poll = null; }
        if (v.status === "finished") {
          if (!kasView) scSet("Settled: the merchant received exactly $" + price.amount + " " + STABLE_RAILS[s.rail].asset + " (" + (sc.sim ? "sandbox simulation" : NET_SHORT) + ").", "ok");
          var detail = { settlement_id: s.id, session_id: s.session_id, rail: s.rail, buyer_kas_txid: s.buyer_kas_txid, swap_tx_hash: s.swap_tx_hash, merchant_stablecoin_tx_hash: s.merchant_stablecoin_tx_hash };
          if (sc.sim) detail.sandbox = true;
          try { window.dispatchEvent(new CustomEvent(STABLE_EVENT, { detail: detail })); } catch (e) { /* ignore */ }
        } else scSet(v.title + ".", v.status === "failed" ? "err" : "note");
        return;
      }
      if (!sc.sim) {
        scSet(s.buyer_kas_txid ? "Payment bound. Tracking the swap\u2026" : (f === BigInt(0) ? "Scan the QR or send the exact KAS amount shown. Payment is detected automatically." : "Send both outputs in one " + NET_TAG + "transaction. Payment is detected automatically."), "note");
        if (!sc.poll) sc.poll = setInterval(pollStable, 3000);
      }
    }
    function pollStable() {
      if (!alive() || !sc.settlement || sc.busy || sc.sim) return;
      var s = sc.settlement;
      // Poll /sync even before buyer_kas_txid is bound so the gateway auto-detects the deposit on-chain.
      var path = "/settlements/" + encodeURIComponent(s.id);
      stableApi(path + "/sync", "POST").then(function (res) {
        if (!alive() || !res.ok || sc.settlement !== s) return;
        var next = checkStableSettlement(res.data, { id: s.id, sessionId: s.session_id, rail: s.rail, usd: price.amount });
        if (next) applyStable(next);
      }, function () { /* keep polling */ });
    }
    function submitStableTxid() {
      if (sc.busy || !sc.settlement) return;
      var value = (scTxInput.value || "").trim().toLowerCase();
      if (!/^[0-9a-f]{64}$/.test(value)) { scTxMsg.textContent = "A " + NET_TAG + "txid is exactly 64 hex characters (0-9, a-f)."; scTxMsg.className = "msg err"; return; }
      if (sc.sim) { runStableSim(value); return; }
      var s = sc.settlement;
      setBusy(true);
      scTxMsg.textContent = "Confirming your payment on Kaspa\u2026";
      scTxMsg.className = "msg note";
      stableApi("/settlements/" + encodeURIComponent(s.id) + "/payment", "POST", { buyer_kas_txid: value }).then(function (res) {
        if (!alive()) return;
        setBusy(false);
        var next = res.ok ? checkStableSettlement(res.data, { id: s.id, sessionId: s.session_id, rail: s.rail, usd: price.amount }) : null;
        if (!next) { if (res.ok) { scTxMsg.textContent = "Unexpected response; refresh the checkout."; scTxMsg.className = "msg err"; } else handleStableFailure(res, "pay"); return; }
        scTxMsg.textContent = "";
        scTxMsg.className = "msg";
        applyStable(next);
      }, function () { if (alive()) { setBusy(false); handleStableFailure(null, "pay"); } });
    }
    // Sandbox simulation: mirrors MockSwapProvider's shapes locally (fixed rate minus 50 bps, deterministic hashes).
    function startStableSim(reason) {
      sc.sim = true;
      scModeEl.className = "badge demo";
      scModeEl.textContent = "Sandbox simulation";
      if (sc.poll) { clearInterval(sc.poll); sc.poll = null; }
      if (!sc.quote) simStableQuote();
      else simStableOpen(readRefund());
      scSet("Sandbox simulation: " + reason + " It mirrors MockSwapProvider on testnet-10. Nothing is charged; do not send KAS.", "note");
    }
    function simAmounts() {
      var rate = st.session && typeof st.session.kas_usd_rate === "string" ? st.session.kas_usd_rate : DEMO_KAS_USD_RATE;
      var at = quoteSompi(price.cents, rate);
      if (!at) return null;
      var x = (BigInt(at) * BigInt(10000) + BigInt(10000 - MOCK_SPREAD_BPS - 1)) / BigInt(10000 - MOCK_SPREAD_BPS);
      var f = stableFee(x, sc.feeBps, BigInt(sc.feeMin));
      return { x: x, f: f, t: x + f };
    }
    function simStableQuote() {
      var a = simAmounts();
      if (!a) { scSet("Could not compute a sandbox quote.", "err"); return; }
      sc.quote = { x: a.x, f: a.f, t: a.t, treasury: null, validUntil: new Date(Date.now() + 600000).toISOString(), provider: "mock", spreadBps: MOCK_SPREAD_BPS };
      showBreakdown(a.x, a.f, a.t, null, null, sc.quote.validUntil);
      lockBtn.removeAttribute("hidden");
    }
    function simStableOpen(refund) {
      if (!refund || sc.settlement) return;
      var a = sc.quote ? { x: sc.quote.x, f: sc.quote.f, t: sc.quote.t } : simAmounts();
      if (!a) return;
      var sid = st.session ? st.session.session_id : "pay_" + randomHex(16);
      var hx = sha256Hex("kasgate-pay-sandbox-swap-v1\n" + sid + "\n" + sc.rail);
      var now = new Date().toISOString();
      applyStable({
        id: hx.slice(0, 8) + "-" + hx.slice(8, 12) + "-4" + hx.slice(13, 16) + "-8" + hx.slice(17, 20) + "-" + hx.slice(20, 32),
        session_id: sid, network: NETWORK, rail: sc.rail, provider: "mock", status: "waiting", provider_status: "waiting", fee_bearer: "buyer",
        merchant_payout_usd: price.amount, merchant_payout_address: payoutFor(sc.rail), buyer_refund_address: refund,
        swap_deposit_address: DEMO_DEPOSIT_ADDRESS, treasury_address: "", swap_input_sompi: a.x.toString(), protocol_fee_sompi: a.f.toString(),
        total_buyer_sompi: a.t.toString(), quote_expires_at: sc.quote ? sc.quote.validUntil : new Date(Date.now() + 600000).toISOString(),
        buyer_kas_txid: null, swap_order_id: "mock-" + hx.slice(32, 48), swap_tx_hash: null, merchant_stablecoin_tx_hash: null,
        error_code: null, error_message: null, created_at: now, updated_at: now, settled_at: null
      });
    }
    function simulateStablePayment() {
      if (!sc.sim || !sc.settlement || sc.settlement.buyer_kas_txid) return;
      runStableSim(sha256Hex("kasgate-pay-sandbox-swap-txid-v1\n" + sc.settlement.session_id));
    }
    function runStableSim(txid) {
      var base = sc.settlement;
      if (!base || base.buyer_kas_txid) return;
      scTxMsg.textContent = "Sandbox: payment accepted (not checked on L1).";
      scTxMsg.className = "msg ok";
      var payout = (base.rail === "base:usdc" ? "0x" : "") + sha256Hex("kasgate-mock-swap-v1\npayout\n" + base.swap_order_id);
      // A short KYC/AML "verifying" hold is shown first so the sandbox demonstrates every state a live swap can pass through.
      var seq = ["confirming", "confirming", "exchanging", "sending", "finished"];
      var raw = ["verifying", "confirming", "exchanging", "sending", "finished"];
      function step(i) {
        var next = {};
        for (var key in base) if (hasOwn(base, key)) next[key] = base[key];
        next.status = seq[i];
        next.provider_status = raw[i];
        next.buyer_kas_txid = txid;
        next.swap_tx_hash = txid;
        next.merchant_stablecoin_tx_hash = seq[i] === "finished" ? payout : null;
        next.settled_at = seq[i] === "finished" ? new Date().toISOString() : null;
        applyStable(next);
        if (i + 1 < seq.length) later(function () { step(i + 1); }, 900);
      }
      step(0);
    }

    setStep(0);
    renderRailAvailability();
    renderFeeTitle();
    if (railComingSoon) {
      kasEl.textContent = "Checkout unavailable";
      setStatus((railId === "kusdt:kaspa" ? "kUSDT on Kaspa L1 is available on Testnet 10 only." : rail.label + " is unavailable.") + " Use Direct KAS, USDC on Base, USDT on Base, USDT on BNB, or USDT on Solana.", "err");
      depositEl.textContent = "\u2014";
      railCard.setAttribute("hidden", "hidden");
      return { close: closeCheckout };
    }
    if (!addressOk) {
      kasEl.textContent = "Checkout unavailable";
      setStatus("The merchant settlement address is missing or not a valid " + rail.label + " address.", "err");
      depositEl.textContent = "\u2014";
      return { close: closeCheckout };
    }
    setStatus("Preparing your " + NET_TAG + "quote\u2026");
    var unavailable = { unavailable: true };
    api("/api/pay/config", "GET").then(function (cfg) {
      if (!alive()) return null;
      if (!cfg.ok || !cfg.data || cfg.data.network !== NETWORK) throw unavailable;
      if (!kusdtCheckout && Array.isArray(cfg.data.supported_rails) && cfg.data.supported_rails.indexOf(railId) < 0) throw { user: true, message: rail.label + " is not enabled on this gateway." };
      // kUSDT settles with real Testnet 10 L1 transactions only, so a kUSDT checkout never asks for a demo session.
      var demo = !kusdtCheckout && wantDemo && cfg.data.sandbox_enabled === true && price.cents >= 50 && price.cents <= 25000;
      var body = {
        merchant_id: merchantId, item_name: item, settlement_asset: asset, settlement_chain: chain,
        settlement_address: address, demo: demo
      };
      if (currency === "USD") {
        body.amount_usd = price.amount;
      } else {
        body.fiat_amount = price.amount;
        body.fiat_currency = currency;
      }
      var origin = originUrl();
      if (origin) body.origin_url = origin;
      if (orderId) body.order_id = orderId;
      if (invoiceId) body.invoice_id = invoiceId;
      if (sku) body.sku = sku;
      if (lineItems) body.line_items = lineItems.items;
      if (refundAddress) body.customer_refund_address = refundAddress;
      return api("/api/pay/sessions", "POST", body);
    }, function () { throw unavailable; }).then(function (res) {
      if (!alive() || res === null || res === undefined) return;
      if (!res.ok) {
        if (res.status >= 500 || res.status === 404) throw unavailable;
        throw { user: true, message: errorText(res, "This checkout could not be created.") };
      }
      if (!isSession(res.data)) throw unavailable;
      if (!checkSession(res.data, { amount: price.amount, currency: currency, settlement: railId, address: address, orderId: orderId, invoiceId: invoiceId })) throw { user: true, message: "The checkout session returned by KasGate Pay did not match this order, so it was not opened." };
      st.mode = "live";
      modeBadge.textContent = res.data.demo ? "Testnet-10 sandbox" : IS_MAINNET ? "Mainnet live" : "Testnet-10 live";
      applySession(res.data);
      if (st.session.status === "pending" && !checkExpiry(st.session)) {
        enableActions(true);
        setStatus(st.session.demo ? "Waiting for payment, or simulate one." : "Waiting for payment\u2026");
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
      else if (wantDemo && !kusdtCheckout) startDemo("the KasGate Pay backend is not reachable from this gateway yet, so this is a local testnet simulation.");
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
    var nextRail = railNorm(next.settlement);
    if (isKusdtSettlement(nextRail)) { config.settlement = "kusdt:kaspa"; config.settlementComingSoon = !KUSDT_ENABLED; }
    else if (isOfferedRail(nextRail)) { config.settlement = nextRail; config.settlementComingSoon = isComingSoonSettlement(nextRail); }
    if (typeof next.address === "string") config.address = next.address.trim();
    if (typeof next.demo === "boolean") config.demo = next.demo;
    if (typeof next.orderId === "string") config.orderId = orderRef(next.orderId);
    if (typeof next.invoiceId === "string") config.invoiceId = orderRef(next.invoiceId);
    if (typeof next.sku === "string") config.sku = skuOf(next.sku);
    if (next.stablecoinPayouts && typeof next.stablecoinPayouts === "object") {
      if (typeof next.stablecoinPayouts["base:usdc"] === "string") config.payouts["base:usdc"] = next.stablecoinPayouts["base:usdc"].trim();
      if (typeof next.stablecoinPayouts["tron:usdt"] === "string") config.payouts["tron:usdt"] = next.stablecoinPayouts["tron:usdt"].trim();
    }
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
    sha256Hex: sha256Hex,
    parseItems: parseItems, parseReceiptItems: parseReceiptItems,
    formatCountdown: formatCountdown,
    buildItemized: buildItemized, rawItemized: rawItemized,
    platformFeeKas: function (kas) { var n = kasToSompi(kas); return n === null ? null : sompiToKas(platformFee(n)); },
    stablecoinRails: STABLE_ORDER.slice(),
    describeSwap: describeSwap,
    checkRefundAddress: checkRefundAddress,
    checkStablecoinSettlement: checkStableSettlement,
    checkStablecoinQuote: checkStableQuote,
    checkStablecoinPayout: stablePayoutOk,
    stablecoinErrorText: function (data) { return errorText({ data: data }, "Request failed."); },
    stablecoinConnected: stableEndpointConnected,
    stablecoinFeeSompi: function (x, bps, min) { var n = sompiOf(x); return n === null || n <= BigInt(0) ? null : stableFee(n, typeof bps === "number" ? bps : FEE_BPS_DEFAULT, BigInt(sompiOf(min) === null ? FEE_MIN_DEFAULT : String(sompiOf(min)))).toString(); },
    stablecoinEndpoint: function () { return config.stablecoinEndpoint; },
    buyKasEnabled: BUY_KAS_ENABLED,
    buildBuyKasHref: buildBuyKasHref,
    isMobileInAppWebView: isMobileInAppWebView,
    openExternalSafely: openExternalSafely,
    buildSingleOutputUri: buildSingleOutputUri,
    buildPlainQrAddress: buildPlainQrAddress
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { scan(); });
  else scan();
})();
`;
}

/** The testnet-10 build of auto.js (tests and the TN10 site). */
export const KASGATE_PAY_AUTO_JS: string = kasgatePayAutoJs("kaspa:testnet-10");
