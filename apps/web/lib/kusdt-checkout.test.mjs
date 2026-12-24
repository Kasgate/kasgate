import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { readFileSync } from "node:fs";
import {
  KUSDT_TN10_COVENANT_ID,
  isKusdtTestnetNetwork,
  kusdtTileFor,
  kusdtUnitsToDecimal,
  kusdtDecimalToUnits,
  kusdtSendAmount,
  usdToKusdtDecimal,
  isKusdtCheckout,
  kusdtPaymentDetails,
  normalizeKusdtTxid,
  kusdtConfirmBody,
  kusdtConfirmPath,
} from "./kusdt-checkout.ts";
import { sendKusdtWithWallet, isKusdtWalletAvailable, KusdtWalletError } from "./wallets/kusdt.ts";
import { kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");
const TN_ADDR = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";
const TXID = "ab".repeat(32);

test("kUSDT network gate: only exact Testnet 10 enables the rail; Mainnet and unknown networks fail closed", () => {
  for (const n of ["kaspa:testnet-10", "testnet-10", " KASPA:TESTNET-10 "]) assert.equal(isKusdtTestnetNetwork(n), true, n);
  for (const n of ["kaspa:mainnet", "mainnet", "testnet", "testnet-11", "kaspa:testnet-11", "", undefined, null, 10]) assert.equal(isKusdtTestnetNetwork(n), false, String(n));
  const tn = kusdtTileFor("kaspa:testnet-10");
  assert.equal(tn.enabled, true);
  assert.equal(tn.disabled, false);
  assert.equal(tn.status, "Testnet 10 experimental");
  assert.match(tn.sub, /KCC-20/);
  assert.match(tn.sub, /6 decimals/);
  assert.match(tn.sub, /no cross chain swap/);
  for (const n of ["kaspa:mainnet", "mainnet", "weird"]) {
    const mn = kusdtTileFor(n);
    assert.equal(mn.enabled, false, n);
    assert.equal(mn.disabled, true, n);
    assert.equal(mn.status, "Coming soon on Mainnet", n);
  }
});

test("kUSDT amounts: exact 6 decimal formatting with BigInt, no floating point drift", () => {
  assert.equal(kusdtUnitsToDecimal(1999550n), "1.999550");
  assert.equal(kusdtUnitsToDecimal(1n), "0.000001");
  assert.equal(kusdtUnitsToDecimal(0n), "0.000000");
  assert.equal(kusdtUnitsToDecimal(123456789012345n), "123456789.012345");
  assert.equal(kusdtDecimalToUnits("1.999550"), 1999550n);
  assert.equal(kusdtDecimalToUnits("0.1"), 100000n);
  assert.equal(kusdtDecimalToUnits("29"), 29000000n);
  for (const bad of ["1.1234567", "-1", "01", "1.", ".5", "1e3", "", "abc", 1.5]) assert.equal(kusdtDecimalToUnits(bad), null, String(bad));
  assert.equal(kusdtSendAmount(25500000n), "25500000");
  assert.equal(kusdtSendAmount(0n), null);
  assert.equal(kusdtSendAmount(10n ** 18n + 1n), null);
  assert.equal(usdToKusdtDecimal("29.00"), "29.000000");
  assert.equal(usdToKusdtDecimal("0.50"), "0.500000");
  assert.equal(usdToKusdtDecimal("7.1"), "7.100000");
});

test("kUSDT checkout detection and payment details", () => {
  assert.equal(isKusdtCheckout({ settlement_asset: "KUSDT", settlement_chain: "kaspa" }), true);
  assert.equal(isKusdtCheckout({ rail: "kusdt:kaspa" }), true);
  assert.equal(isKusdtCheckout({ settlement_asset: "kusdt" }), true);
  assert.equal(isKusdtCheckout({ kusdt_settlement: {} }), true);
  assert.equal(isKusdtCheckout({ settlement_asset: "KAS", settlement_chain: "kaspa" }), false);
  assert.equal(isKusdtCheckout({ settlement_asset: "USDT", settlement_chain: "base" }), false);
  assert.equal(isKusdtCheckout(null), false);
  const d = kusdtPaymentDetails({ settlement_asset: "KUSDT", settlement_chain: "kaspa", settlement_address: TN_ADDR, amount_usd: "29.00" });
  assert.deepEqual(d, { address: TN_ADDR, amount: "29.000000", units: 29000000n, covenantId: KUSDT_TN10_COVENANT_ID });
  const u = kusdtPaymentDetails({ settlement_address: TN_ADDR, kusdt_settlement: { amount_units: 1999550 } });
  assert.equal(u.amount, "1.999550");
  assert.equal(u.units, 1999550n);
  // Fail closed: mainnet address, missing amount, or a foreign covenant id shows nothing payable.
  assert.equal(kusdtPaymentDetails({ settlement_address: "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr", amount_usd: "1.00" }), null);
  assert.equal(kusdtPaymentDetails({ settlement_address: TN_ADDR }), null);
  assert.equal(kusdtPaymentDetails({ settlement_address: TN_ADDR, amount_usd: "1.00", kusdt_settlement: { covenant_id: "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3" } }), null);
});

test("kUSDT txid fallback: 64 hex validation and confirm payload", () => {
  assert.equal(normalizeKusdtTxid(" " + TXID.toUpperCase() + " "), TXID);
  for (const bad of [TXID.slice(1), TXID + "a", "zz".repeat(32), "", null]) assert.equal(normalizeKusdtTxid(bad), null, String(bad));
  assert.deepEqual(kusdtConfirmBody(TXID), { txid: TXID });
  assert.equal(kusdtConfirmBody("nope"), null);
  assert.equal(kusdtConfirmPath("pay_abc"), "/api/pay/sessions/pay_abc/confirm");
});

function fakeWallet(opts = {}) {
  const calls = [];
  const provider = {
    request: async ({ method, params }) => {
      calls.push({ method, params });
      if (method === "kaspa_getNetwork") return opts.network ?? "testnet-10";
      if (method === "kaspa_requestAccounts") {
        if (opts.connectError) throw opts.connectError;
        return [TN_ADDR];
      }
      if (method === "kusdt_send") {
        if (opts.sendError) throw opts.sendError;
        return "result" in opts ? opts.result : { txid: TXID };
      }
      throw Object.assign(new Error("unsupported"), { code: 4200 });
    },
  };
  return { host: { kusdt: provider }, calls };
}

test("kUSDT Wallet adapter: kusdt_send gets the merchant address and base unit amount, returns txid", async () => {
  const w = fakeWallet();
  assert.equal(isKusdtWalletAvailable(w.host), true);
  assert.equal(isKusdtWalletAvailable({}), false);
  const r = await sendKusdtWithWallet({ to: TN_ADDR, amount: "25.500000", siteNetwork: "kaspa:testnet-10", host: w.host });
  assert.deepEqual(r, { txid: TXID });
  const send = w.calls.find((c) => c.method === "kusdt_send");
  assert.deepEqual(send.params, { to: TN_ADDR, amount: "25500000" });
  assert.ok(w.calls.some((c) => c.method === "kaspa_requestAccounts"));
});

test("kUSDT Wallet adapter: refuses Mainnet site, wallet network mismatch, bad input", async () => {
  for (const site of ["kaspa:mainnet", "mainnet", "unknown", undefined]) {
    const w = fakeWallet();
    await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: site, host: w.host }), (e) => e instanceof KusdtWalletError && e.code === "kusdt_not_testnet");
    assert.equal(w.calls.length, 0, "wallet never contacted off Testnet 10");
  }
  const mm = fakeWallet({ network: "mainnet" });
  await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: mm.host }), (e) => e.code === "kusdt_wallet_network_mismatch");
  assert.ok(!mm.calls.some((c) => c.method === "kusdt_send"));
  const bad = fakeWallet();
  await assert.rejects(sendKusdtWithWallet({ to: "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr", amount: "1.000000", siteNetwork: "testnet-10", host: bad.host }), (e) => e.code === "kusdt_invalid_payment");
  await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.0000001", siteNetwork: "testnet-10", host: bad.host }), (e) => e.code === "kusdt_invalid_payment");
  await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: {} }), (e) => e.code === "kusdt_wallet_missing");
});

test("kUSDT Wallet adapter: rejection, unsupported, and missing txid map to plain messages", async () => {
  const rej = fakeWallet({ sendError: Object.assign(new Error("User rejected"), { code: 4001 }) });
  await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: rej.host }), (e) => e.code === "kusdt_rejected" && /cancelled/.test(e.message));
  const un = fakeWallet({ sendError: Object.assign(new Error("nope"), { code: 4200 }) });
  await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: un.host }), (e) => e.code === "kusdt_unsupported");
  for (const result of [{}, { txid: "1234" }, null, undefined]) {
    const nt = fakeWallet({ result });
    await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: nt.host }), (e) => e.code === "kusdt_no_txid");
  }
  // Direct kusdt_send function form.
  const direct = { kusdt: { kusdt_send: async ({ to, amount }) => ({ txid: to === TN_ADDR && amount === "1999550" ? TXID.toUpperCase() : "x" }) } };
  assert.deepEqual(await sendKusdtWithWallet({ to: TN_ADDR, amount: "1.999550", siteNetwork: "testnet-10", host: direct }), { txid: TXID });
});

test("no kaspa: QR for kUSDT: panel and auto.js kUSDT card never render a QR, hosted checkout skips the KAS QR", () => {
  const panel = src("components/kusdt-checkout-panel.tsx");
  assert.ok(!/QrCode|KaspaQrCard|buildKaspaQrUri|encodeQr/.test(panel));
  assert.match(panel, /data-kusdt-qr="none"/);
  const checkout = src("components/pay-v2-checkout.tsx");
  assert.ok(checkout.includes("if (isKusdtCheckoutSession || isKusdtBlockedHere) return null;"));
  assert.match(checkout, /const isKusdtBlockedHere = !KUSDT_TN10_ENABLED && isKusdtNamedCheckout;/);
  assert.match(checkout, /<KusdtCheckoutPanel/);
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  const card = auto.slice(auto.indexOf("var kusdtCard = h("), auto.indexOf("function renderKusdt("));
  assert.ok(card.length > 100);
  assert.ok(!/qr/i.test(card.replace(/"data-kasgate-kusdt-qr": "none"/, "")), "kUSDT card has no QR element");
  assert.match(auto, /function renderWallet\(s\) \{[\s\S]*?if \(kusdtCheckout \|\| sessionNamesKusdt\(s\)\) \{ walletCard\.setAttribute\("hidden", "hidden"\); return; \}/);
});

test("auto.js: Mainnet kUSDT tile stays disabled and coming soon on Mainnet; Testnet 10 tile is enabled", () => {
  const mn = kasgatePayAutoJs("kaspa:mainnet");
  assert.ok(mn.includes('disabled: "disabled", "data-kasgate-rail": "kusdt:kaspa", "data-kasgate-rail-status": "coming_soon"'));
  assert.ok(mn.includes("var KUSDT_ENABLED = !IS_MAINNET"));
  const tn = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(tn.includes('"data-kasgate-rail-status": "experimental"'));
  assert.ok(tn.includes('onclick: function () { selectKusdt(); }'));
});

test("kUSDT docs disclose Testnet 10 experimental status and Mainnet gating", () => {
  const docs = src("app/docs/pay/page.tsx");
  assert.match(docs, /id="kusdt-testnet"/);
  assert.match(docs, /Testnet 10 experimental/);
  assert.match(docs, /Coming soon on Mainnet/);
  const seo = src("lib/seo.ts");
  assert.equal((seo.match(/kusdt:kaspa/g) || []).length >= 2, true);
});
void vm;
