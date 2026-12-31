import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { getDocMarkdownForSlug } from "./docs-markdown.ts";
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
  isKasgateReceiptV2,
  normalizeKusdtTxid,
  kusdtConfirmBody,
  kusdtConfirmPath,
} from "./kusdt-checkout.ts";
import { sendKusdtWithWallet, isKusdtWalletAvailable, KusdtWalletError } from "./wallets/kusdt.ts";
import { kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";
import { checkCreateSessionRequest } from "./kasgate-pay.ts";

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
  // Direct kusdt_send function form, with a network getter that reports Testnet 10.
  const direct = { kusdt: { kaspa_getNetwork: async () => "testnet-10", kusdt_send: async ({ to, amount }) => ({ txid: to === TN_ADDR && amount === "1999550" ? TXID.toUpperCase() : "x" }) } };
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
  assert.ok(!mn.includes('"data-kasgate-rail": "kusdt:kaspa", "data-kasgate-rail-status": "coming_soon"'));
  assert.ok(mn.includes("if (KUSDT_ENABLED)"));
  assert.ok(mn.includes("var KUSDT_ENABLED = !IS_MAINNET"));
  const tn = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(tn.includes('"data-kasgate-rail-status": "experimental"'));
  assert.ok(tn.includes('onclick: function () { selectKusdt(); }'));
});

test("kUSDT docs disclose Testnet 10 experimental status and Mainnet gating", () => {
  const docs = src("app/docs/pay/page.tsx");
  assert.match(docs, /id="kusdt-testnet"/);
  assert.match(docs, /Testnet 10 experimental/);
  assert.doesNotMatch(docs, /Coming soon on Mainnet/);
  assert.match(docs, /stays gated until an independent audit and liquidity/);
  for (const testnet of [false, true]) {
    assert.doesNotMatch(getDocMarkdownForSlug("pay", testnet) ?? "", /Coming soon on Mainnet/i);
  }
  const seo = src("lib/seo.ts");
  assert.equal((seo.match(/kusdt:kaspa/g) || []).length >= 2, true);
});
void vm;

// ---------------------------------------------------------------- Round 2 regression tests (wire contract with the gateway kUSDT rail)

test("Round 2 HIGH-1: kUSDT checkouts never request a demo session", () => {
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(auto.includes("var demo = !kusdtCheckout && wantDemo && cfg.data.sandbox_enabled === true"));
  const sandbox = src("components/kasgate-pay-sandbox.tsx");
  assert.ok(sandbox.includes("demo: !kusdtSelected,"));
  assert.ok(!/configure\(\{[^}]*demo: true/.test(sandbox));
});

test("Round 2 HIGH-2: covenant id is read from the block or top level and any present mismatch fails closed", () => {
  const base = { settlement_address: TN_ADDR, amount_usd: "5.00" };
  const other = "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3";
  assert.equal(kusdtPaymentDetails({ ...base }).covenantId, KUSDT_TN10_COVENANT_ID);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: KUSDT_TN10_COVENANT_ID }).covenantId, KUSDT_TN10_COVENANT_ID);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: " " + KUSDT_TN10_COVENANT_ID.toUpperCase() + " " }).covenantId, KUSDT_TN10_COVENANT_ID);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: null }).covenantId, KUSDT_TN10_COVENANT_ID);
  assert.equal(kusdtPaymentDetails({ ...base, kusdt_settlement: { covenant_id: KUSDT_TN10_COVENANT_ID } }).covenantId, KUSDT_TN10_COVENANT_ID);
  for (const bad of [other, "", "   ", "abc", KUSDT_TN10_COVENANT_ID.slice(1), 123, {}, [], true]) {
    assert.equal(kusdtPaymentDetails({ ...base, covenant_id: bad }), null, "top level " + JSON.stringify(bad));
    assert.equal(kusdtPaymentDetails({ ...base, kusdt_settlement: { covenant_id: bad } }), null, "block " + JSON.stringify(bad));
  }
  // A malformed block id is not rescued by a good top level id.
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: KUSDT_TN10_COVENANT_ID, kusdt_settlement: { covenant_id: 7 } }), null);
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(auto.includes("var covList = [block.covenant_id, sess.covenant_id];"));
  assert.ok(auto.includes('(typeof rawCov !== "string" || rawCov.trim().toLowerCase() !== KUSDT_COVENANT_ID)) return null;'));
  assert.ok(!auto.includes('var cov = typeof block.covenant_id === "string" ? block.covenant_id : KUSDT_COVENANT_ID;'));
});

test("Round 2 MEDIUM-1: top level amount_token_units is used and declared decimals must be 6", () => {
  const base = { settlement_address: TN_ADDR, amount_usd: "5.00" };
  const d = kusdtPaymentDetails({ ...base, amount_token_units: 1999550, token_decimals: 6, covenant_id: KUSDT_TN10_COVENANT_ID });
  assert.equal(d.amount, "1.999550");
  assert.equal(d.units, 1999550n);
  assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: "2500000" }).amount, "2.500000");
  // block.amount_units wins over top level amount_token_units.
  assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: 2500000, kusdt_settlement: { amount_units: 1999550 } }).amount, "1.999550");
  for (const bad of [8, 0, 18, "6", 6.5]) {
    assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: 1999550, token_decimals: bad }), null, "top decimals " + String(bad));
    assert.equal(kusdtPaymentDetails({ ...base, kusdt_settlement: { amount_units: 1999550, token_decimals: bad } }), null, "block decimals " + String(bad));
  }
  assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: 1999550, token_decimals: null }).amount, "1.999550");
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  const order = ["unitsOf(block.amount_units)", "unitsOf(sess.amount_token_units)", "unitsOf(sess.kusdt_amount_units)", "unitsOf(sess.amount_units)"].map((x) => auto.indexOf(x));
  assert.ok(order.every((i) => i > 0) && order.every((v, i) => i === 0 || v > order[i - 1]), "auto.js reads units in the contract order");
  assert.ok(auto.includes("if (decimalsList[di] !== undefined && decimalsList[di] !== null && decimalsList[di] !== 6) return null;"));
});

test("Round 2 MEDIUM-2: Testnet 10 accepts only the exact KUSDT on kaspa pair", () => {
  const saved = process.env.NEXT_PUBLIC_KASPA_NETWORK;
  try {
    process.env.NEXT_PUBLIC_KASPA_NETWORK = "kaspa:testnet-10";
    const base = { merchant_id: "demo-store", amount_usd: "29.00", settlement_address: TN_ADDR };
    const good = checkCreateSessionRequest({ ...base, settlement_asset: "kusdt", settlement_chain: "KASPA" });
    assert.equal(good.ok, true);
    assert.equal(good.value.settlement_asset, "KUSDT");
    assert.equal(good.value.settlement_chain, "kaspa");
    for (const [settlement_asset, settlement_chain] of [["KUSDT", "ethereum"], ["KUSDT", "base"], ["kaspa", "kusdt"], ["kusdt", "KUSDT"]]) {
      const r = checkCreateSessionRequest({ ...base, settlement_asset, settlement_chain });
      assert.equal(r.ok, false, settlement_asset + ":" + settlement_chain);
      assert.equal(r.code, "unsupported_rail");
    }
    process.env.NEXT_PUBLIC_KASPA_NETWORK = "kaspa:mainnet";
    for (const [settlement_asset, settlement_chain] of [["KUSDT", "kaspa"], ["KUSDT", "ethereum"], ["kaspa", "kusdt"]]) {
      const r = checkCreateSessionRequest({ ...base, settlement_asset, settlement_chain });
      assert.equal(r.ok, false);
      assert.equal(r.code, "unsupported_rail");
      assert.match(r.error, /only available on Testnet 10/);
    }
  } finally {
    if (saved === undefined) delete process.env.NEXT_PUBLIC_KASPA_NETWORK; else process.env.NEXT_PUBLIC_KASPA_NETWORK = saved;
  }
});

test("Round 2 LOW-1: kusdt_send fallback wallets must report Testnet 10 before sending", async () => {
  let sent = 0;
  const mk = (extra) => ({ kusdt: { kusdt_send: async () => { sent++; return { txid: TXID }; }, ...extra } });
  // No network getter at all: fail closed, nothing sent.
  await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: mk({}) }), (e) => e.code === "kusdt_wallet_network_unknown");
  assert.equal(sent, 0);
  for (const net of ["mainnet", "simnet", undefined, "kaspa:testnet-10"]) {
    await assert.rejects(sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: mk({ kaspa_getNetwork: async () => net }) }), (e) => e.code === "kusdt_wallet_network_mismatch", String(net));
  }
  assert.equal(sent, 0);
  assert.deepEqual(await sendKusdtWithWallet({ to: TN_ADDR, amount: "1.000000", siteNetwork: "testnet-10", host: mk({ getNetwork: () => "testnet-10" }) }), { txid: TXID });
  assert.equal(sent, 1);
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(auto.includes('if (typeof p.kaspa_getNetwork === "function") return p.kaspa_getNetwork();'));
  assert.ok(auto.includes('if (typeof p.getNetwork === "function") return p.getNetwork();'));
  const guard = auto.indexOf("Fallback wallets that only expose kusdt_send");
  const send = auto.indexOf('p.kusdt_send({ to: d.address, amount: d.units })');
  assert.ok(guard > 0 && send > guard, "auto.js checks the fallback wallet network before kusdt_send");
});

test("Round 2 LOW-2: sandbox accepts well formed kasgate-receipt-v2 receipts with kusdt_settlement", () => {
  const v2 = {
    scheme: "kasgate-receipt-v2", endpoint_slug: "pay/demo-store", key_id: "11".repeat(32), request_sha256: "22".repeat(32),
    response_sha256: "33".repeat(32), response_status: 200, settled_at: "2026-12-24T05:00:00Z", txid: TXID,
    gateway_signature: "44".repeat(64), network: "kaspa:testnet-10",
    kusdt_settlement: { covenant_id: KUSDT_TN10_COVENANT_ID, amount_units: 1999550, decimals: 6, output_index: 0, txid: TXID, network: "kaspa:testnet-10" },
  };
  assert.equal(isKasgateReceiptV2(v2), true);
  const { kusdt_settlement, ...plain } = v2;
  assert.equal(isKasgateReceiptV2({ ...plain, network: "kaspa:mainnet" }), true);
  assert.equal(isKasgateReceiptV2({ ...v2, scheme: "kasgate-receipt-v1" }), false);
  assert.equal(isKasgateReceiptV2({ ...v2, kusdt_settlement: { ...kusdt_settlement, covenant_id: "55".repeat(32) } }), false);
  assert.equal(isKasgateReceiptV2({ ...v2, kusdt_settlement: { ...kusdt_settlement, decimals: 8 } }), false);
  assert.equal(isKasgateReceiptV2({ ...v2, kusdt_settlement: { ...kusdt_settlement, txid: "66".repeat(32) } }), false);
  assert.equal(isKasgateReceiptV2({ ...v2, network: "kaspa:mainnet" }), false);
  assert.equal(isKasgateReceiptV2({ ...v2, gateway_signature: null }), false);
  assert.equal(isKasgateReceiptV2(null), false);
  const sandbox = src("components/kasgate-pay-sandbox.tsx");
  assert.ok(sandbox.includes("isKasgateReceiptV1(receipt) || receiptV2"));
});

// ---------------------------------------------------------------- Round 3 regression tests

test("Round 3 MEDIUM-1: sandbox configure passes the order id to auto.js", () => {
  const sandbox = src("components/kasgate-pay-sandbox.tsx");
  const start = sandbox.indexOf("window.KasGatePay.configure({");
  const block = sandbox.slice(start, sandbox.indexOf("});", start));
  assert.ok(start > 0);
  assert.ok(block.includes('orderId: orderOk ? orderId : "",'), block);
  assert.ok(block.includes('invoiceId: invoiceOk ? invoiceId : "",'), block);
  assert.ok(block.includes("demo: !kusdtSelected,"), block);
});

test("Round 3 LOW-1: when block and top level covenant ids are both present, both must match the pinned id", () => {
  const base = { settlement_address: TN_ADDR, amount_usd: "5.00" };
  const other = "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3";
  const ok = kusdtPaymentDetails({ ...base, covenant_id: KUSDT_TN10_COVENANT_ID, kusdt_settlement: { covenant_id: KUSDT_TN10_COVENANT_ID.toUpperCase() } });
  assert.equal(ok.covenantId, KUSDT_TN10_COVENANT_ID);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: other, kusdt_settlement: { covenant_id: KUSDT_TN10_COVENANT_ID } }), null);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: KUSDT_TN10_COVENANT_ID, kusdt_settlement: { covenant_id: other } }), null);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: "", kusdt_settlement: { covenant_id: KUSDT_TN10_COVENANT_ID } }), null);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: 5, kusdt_settlement: { covenant_id: KUSDT_TN10_COVENANT_ID } }), null);
  assert.equal(kusdtPaymentDetails({ ...base, covenant_id: other, kusdt_settlement: { amount_units: 1000000 } }), null);
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(auto.includes("var covList = [block.covenant_id, sess.covenant_id];"));
});

test("Round 3 LOW-2: an explicit integer units field that is present but invalid fails closed", () => {
  const base = { settlement_address: TN_ADDR, amount_usd: "5.00" };
  for (const bad of [0, true, -5, 1.5, "", "abc", "0", "-1", "1.5", {}, []]) {
    assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: bad }), null, "amount_token_units " + JSON.stringify(bad));
    assert.equal(kusdtPaymentDetails({ ...base, kusdt_amount_units: bad }), null, "kusdt_amount_units " + JSON.stringify(bad));
    assert.equal(kusdtPaymentDetails({ ...base, amount_units: bad }), null, "amount_units " + JSON.stringify(bad));
    assert.equal(kusdtPaymentDetails({ ...base, kusdt_settlement: { amount_units: bad } }), null, "block amount_units " + JSON.stringify(bad));
  }
  // An invalid explicit field is not rescued by another valid units field.
  assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: 0, kusdt_settlement: { amount_units: 1999550 } }), null);
  // Absent or null explicit fields still fall back to amount_usd.
  assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: null }).amount, "5.000000");
  assert.equal(kusdtPaymentDetails({ ...base }).amount, "5.000000");
  assert.equal(kusdtPaymentDetails({ ...base, amount_token_units: 1999550 }).amount, "1.999550");
  const auto = kasgatePayAutoJs("kaspa:testnet-10");
  assert.ok(auto.includes("var explicitUnits = [block.amount_units, sess.amount_token_units, sess.kusdt_amount_units, sess.amount_units];"));
});

test("Round 3 NIT-1: receipt v2 kusdt_settlement must be on kaspa:testnet-10 with a non negative integer output_index", () => {
  const ks = { covenant_id: KUSDT_TN10_COVENANT_ID, amount_units: 1999550, decimals: 6, output_index: 0, txid: TXID, network: "kaspa:testnet-10" };
  const v2 = {
    scheme: "kasgate-receipt-v2", endpoint_slug: "pay/demo-store", key_id: "11".repeat(32), request_sha256: "22".repeat(32),
    response_sha256: "33".repeat(32), response_status: 200, settled_at: "2026-12-24T05:00:00Z", txid: TXID,
    gateway_signature: "44".repeat(64), network: "kaspa:testnet-10", kusdt_settlement: ks,
  };
  assert.equal(isKasgateReceiptV2(v2), true);
  assert.equal(isKasgateReceiptV2({ ...v2, kusdt_settlement: { ...ks, output_index: 3 } }), true);
  for (const bad of [undefined, null, "kaspa:mainnet", "testnet-10", ""]) {
    assert.equal(isKasgateReceiptV2({ ...v2, kusdt_settlement: { ...ks, network: bad } }), false, "network " + String(bad));
  }
  for (const bad of [undefined, null, -1, 1.5, "0", NaN, Infinity]) {
    assert.equal(isKasgateReceiptV2({ ...v2, kusdt_settlement: { ...ks, output_index: bad } }), false, "output_index " + String(bad));
  }
});
