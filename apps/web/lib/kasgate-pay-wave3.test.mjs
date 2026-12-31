import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import {
  buildItemizedReceipt,
  checkCreateSessionRequest,
  checkLineItems,
  formatCountdown,
  getRail,
  isCustomerRefundAddress,
  kasToSompi,
  KASGATE_PAY_ITEMIZED_RECEIPT_EVENT,
  lineItemsTotalCents,
  parseLineItemsAttr,
  parseReceiptLineItems,
  rawItemizedReceipt,
  platformFeeSompi,
  rateLockRemainingSeconds,
  RATE_LOCK_SECONDS,
  RECONCILIATION_STATUSES,
  sompiToKas,
  verbatimReceiptJson,
} from "./kasgate-pay.ts";
import { KASGATE_PAY_AUTO_JS } from "./kasgate-pay-auto-js.ts";

const SID = "pay_" + "0123456789abcdef".repeat(2);
const KAS_ADDR = getRail("kas:kaspa").sampleAddress;
const EVM_ADDR = getRail("usdc:base").sampleAddress;
const ITEMS = [
  { name: "Sticker pack", sku: "STK-5", quantity: 2, unit_usd: "4.99" },
  { name: "KasGate T-shirt", sku: "TEE-01", quantity: 1, unit_usd: "24" },
];
const BASE_REQ = {
  merchant_id: "demo-store",
  amount_usd: "33.98",
  settlement_asset: "USDC",
  settlement_chain: "base",
  settlement_address: EVM_ADDR,
  demo: true,
};

test("create session forwards validated order_id, invoice_id, line_items and customer_refund_address", () => {
  const r = checkCreateSessionRequest({ ...BASE_REQ, order_id: "ORD-1001", invoice_id: "INV/2026#77", line_items: ITEMS, customer_refund_address: KAS_ADDR });
  assert.equal(r.ok, true, r.ok ? "" : r.error);
  assert.equal(r.value.order_id, "ORD-1001");
  assert.equal(r.value.invoice_id, "INV/2026#77");
  assert.deepEqual(r.value.line_items, [
    { name: "Sticker pack", sku: "STK-5", quantity: 2, unit_usd: "4.99" },
    { name: "KasGate T-shirt", sku: "TEE-01", quantity: 1, unit_usd: "24.00" },
  ]);
  assert.equal(r.value.customer_refund_address, KAS_ADDR);
  // Unknown fields are never forwarded.
  const extra = checkCreateSessionRequest({ ...BASE_REQ, evil: "x", __proto__: { polluted: 1 } });
  assert.equal(extra.ok, true);
  assert.deepEqual(Object.keys(extra.value).sort(), ["amount_usd", "demo", "merchant_id", "settlement_address", "settlement_asset", "settlement_chain"]);
  const bad = [
    { order_id: "" },
    { order_id: "-starts-with-dash" },
    { order_id: "x".repeat(129) },
    { order_id: "<script>" },
    { invoice_id: "inv 1" },
    { invoice_id: 7 },
    { line_items: [] },
    { line_items: "[]" },
    { line_items: [{ ...ITEMS[0], quantity: 0 }] },
    { line_items: [{ ...ITEMS[0], quantity: 1.5 }] },
    { line_items: [{ ...ITEMS[0], unit_usd: "-1" }] },
    { line_items: [{ ...ITEMS[0], unit_usd: "1e3" }] },
    { line_items: [{ ...ITEMS[0], extra: true }] },
    { line_items: [{ ...ITEMS[0], name: "a\u0000b" }] },
    { line_items: [{ ...ITEMS[0], sku: "bad sku" }] },
    { line_items: ITEMS.slice(0, 1) },
    { line_items: Array.from({ length: 51 }, () => ({ name: "x", quantity: 1, unit_usd: "0.01" })) },
    { customer_refund_address: "kaspa:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5" },
    { customer_refund_address: " " + KAS_ADDR },
  ];
  for (const patch of bad) assert.equal(checkCreateSessionRequest({ ...BASE_REQ, ...patch }).ok, false, JSON.stringify(patch).slice(0, 80));
});

test("line items: strict shape, bounds and integer cent totals", () => {
  assert.equal(lineItemsTotalCents(checkLineItems(ITEMS).value), 3398);
  assert.equal(parseLineItemsAttr(JSON.stringify(ITEMS)).ok, true);
  assert.equal(parseLineItemsAttr("{not json").ok, false);
  assert.equal(parseLineItemsAttr("x".repeat(8001)).ok, false);
  assert.equal(parseLineItemsAttr(JSON.stringify([{ name: "x", quantity: 10001, unit_usd: "1" }])).ok, false);
  assert.equal(checkLineItems([Object.create({ name: "x" })]).ok, false, "prototype tricks are rejected");
  assert.equal(isCustomerRefundAddress(EVM_ADDR), true);
  assert.equal(isCustomerRefundAddress("TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY"), false, "TRON is not a gateway refund address");
  assert.equal(isCustomerRefundAddress("nope"), false);
});

test("rate lock countdown, platform fee and fixed-point KAS", () => {
  assert.equal(RATE_LOCK_SECONDS, 900);
  assert.deepEqual([...RECONCILIATION_STATUSES], ["pending", "kas_confirmed", "stablecoin_settled", "reconciled"]);
  assert.equal(formatCountdown(900), "15:00");
  assert.equal(formatCountdown(61), "01:01");
  assert.equal(formatCountdown(0), "00:00");
  assert.equal(formatCountdown(-5), "00:00");
  assert.equal(formatCountdown(Number.NaN), "00:00");
  assert.equal(formatCountdown(10 ** 9), "99:59");
  const now = Date.parse("2026-12-12T00:00:00Z");
  assert.equal(rateLockRemainingSeconds("2026-12-12T00:15:00Z", now), 900);
  assert.equal(rateLockRemainingSeconds("2026-12-12T00:00:00.400Z", now), 1);
  assert.equal(rateLockRemainingSeconds("2026-12-11T23:00:00Z", now), 0);
  assert.equal(rateLockRemainingSeconds("garbage", now), null);
  assert.equal(rateLockRemainingSeconds(undefined, now), null);
  // max(1.5%, 0.2 KAS), rounded up, never above the gross amount.
  assert.equal(platformFeeSompi(339_800_000_00n), 2_548_500_00n); // exact 0.75 % from 26.67 KAS
  assert.equal(platformFeeSompi(1_000_000_000n), 0n); // waived under 26.67 KAS
  assert.equal(platformFeeSompi(10_000_000n), 0n);
  assert.equal(platformFeeSompi(2_666_666_534n), 20_000_000n); // first charged amount
  assert.equal(platformFeeSompi(0n), 0n);
  assert.equal(kasToSompi("0.2"), 20_000_000n);
  assert.equal(kasToSompi("339.8"), 33_980_000_000n);
  assert.equal(kasToSompi("1e-8"), null);
  assert.equal(kasToSompi("-1"), null);
  assert.equal(kasToSompi("0.123456789"), null);
  assert.equal(sompiToKas(1n), "0.00000001");
  assert.equal(sompiToKas(20_000_000n), "0.2");
  assert.equal(sompiToKas(33_980_000_000n), "339.8");
});

const RECEIPT = {
  endpoint_slug: "pay-sandbox/demo-store",
  key_id: "a".repeat(64),
  request_sha256: "b".repeat(64),
  response_sha256: "c".repeat(64),
  response_status: 200,
  scheme: "kasgate-receipt-v1",
  settled_at: "2026-12-12T00:05:00Z",
  txid: "e".repeat(64),
  gateway_signature: "f".repeat(128),
};
const SETTLED = {
  session_id: SID,
  status: "settled",
  network: "kaspa:testnet-10",
  merchant_id: "demo-store",
  amount_usd: "33.98",
  quoted_sompi: "33980000000",
  kas_usd_rate: "0.10000000",
  settlement_asset: "USDC",
  settlement_chain: "base",
  settlement_address: EVM_ADDR,
  deposit_address: "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk",
  settled_at: "2026-12-12T00:05:00Z",
  settlement_kind: "sandbox_simulated",
  txid: null,
  payout: { payout_tx_ref: "d".repeat(64), status: "simulated_settled" },
  receipt: RECEIPT,
  order_id: "ORD-1001",
  invoice_id: "INV-77",
  line_items: ITEMS,
  receipt_id: "rcpt_0001",
};

test("itemized receipt: derived from the session, gateway fields preferred, hostile values dropped", () => {
  const r = buildItemizedReceipt(SETTLED);
  assert.equal(r.receipt_id, "rcpt_0001");
  assert.equal(r.order_id, "ORD-1001");
  assert.equal(r.invoice_id, "INV-77");
  assert.equal(r.line_items.length, 2);
  assert.equal(r.gross_usd, "33.98");
  assert.equal(r.kas_amount, "339.8");
  assert.equal(r.scheme, "kasgate-pay-itemized-receipt-v1");
  assert.equal(r.platform_fee_kas, "2.5485");
  assert.equal(r.net_settlement_kas, "337.2515");
  assert.equal(r.kas_tx_id, "e".repeat(64));
  assert.equal(r.settlement_tx_hash, "d".repeat(64));
  assert.equal(r.tn10_sandbox, true);
  assert.equal(r.proof.signed, true);
  assert.equal(r.proof.signature, "f".repeat(128));
  const fromGateway = buildItemizedReceipt({
    ...SETTLED,
    itemized_receipt: { receipt_id: "rcpt_gw", platform_fee_kas: "5.1", net_settlement_kas: "334.7", settlement_tx_hash: "0x" + "1".repeat(64), kas_tx_id: "2".repeat(64), settlement_mode: "l1" },
  });
  assert.equal(fromGateway.receipt_id, "rcpt_gw");
  assert.equal(fromGateway.platform_fee_kas, "5.1");
  assert.equal(fromGateway.net_settlement_kas, "334.7");
  assert.equal(fromGateway.settlement_tx_hash, "0x" + "1".repeat(64));
  assert.equal(fromGateway.settlement_mode, "l1");
  assert.equal(fromGateway.tn10_sandbox, false);
  assert.equal(fromGateway.kas_tx_id, "2".repeat(64));
  const hostile = buildItemizedReceipt({
    ...SETTLED,
    order_id: "<img src=x onerror=alert(1)>",
    receipt_id: "\u0000",
    itemized_receipt: { receipt_id: "<b>", signature: "javascript:alert(1)", settlement_tx_hash: "<svg/onload=1>", line_items: [{ name: "x", quantity: 1, unit_usd: "1", __proto__: {} , extra: 1 }], platform_fee_kas: "1e3" },
  });
  assert.equal(hostile.order_id, null);
  assert.equal(hostile.receipt_id, null);
  assert.equal(hostile.proof.signature, "f".repeat(128));
  assert.equal(hostile.settlement_tx_hash, "d".repeat(64));
  // L1: receipt lines use the gateway limits and are validated per line, so a valid "1" unit price is kept (normalised to "1.00") and unknown keys dropped.
  assert.equal(JSON.stringify(hostile.line_items), JSON.stringify([{ name: "x", quantity: 1, unit_usd: "1.00" }]));
  assert.equal(hostile.platform_fee_kas, "2.5485");
  assert.equal(buildItemizedReceipt({ ...SETTLED, status: "pending" }), null);
  assert.equal(buildItemizedReceipt({ ...SETTLED, session_id: "pay_../../x" }), null);
});

// ---- auto.js ----------------------------------------------------------------------------------------------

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
const byAttr = (root, name) => findAll(root, (n) => n.hasAttribute(name))[0];

function loadAutoJsDom(responder) {
  const script = new FakeEl("script");
  script.src = "https://kasgate.test/pay/v1/auto.js";
  script.setAttribute("src", script.src);
  script.setAttribute("data-merchant", "Demo Store");
  script.setAttribute("data-merchant-id", "demo-store");
  script.setAttribute("data-settlement", "usdc:base");
  script.setAttribute("data-address", EVM_ADDR);
  script.setAttribute("data-order-id", "ORD-PAGE");
  script.setAttribute("data-api-base", "https://kasgate.test");
  const body = new FakeEl("body");
  const events = [];
  const calls = [];
  const document = {
    readyState: "complete",
    currentScript: script,
    title: "Shop",
    body,
    documentElement: { style: {} },
    activeElement: null,
    createElement: (t) => new FakeEl(t),
    createElementNS: (_ns, t) => new FakeEl(t),
    createTextNode: (s) => new FakeNode(String(s)),
    addEventListener() {},
    removeEventListener() {},
    querySelectorAll: () => [],
  };
  const window = {
    location: { protocol: "https:", origin: "https://shop.example", pathname: "/p", href: "https://shop.example/p" },
    crypto: globalThis.crypto,
    console: { warn() {}, log() {} },
    dispatchEvent: (e) => events.push(e),
  };
  async function fetch(url, init) {
    const path = String(url).replace("https://kasgate.test", "");
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ path, method: init.method, body });
    const [status, data] = responder(path, body);
    return { ok: status >= 200 && status < 300, status, text: async () => JSON.stringify(data) };
  }
  class CustomEvent {
    constructor(type, init) { this.type = type; this.detail = init && init.detail; }
  }
  const context = vm.createContext({
    window, document, URL, console, setTimeout, clearTimeout, setInterval, clearInterval, BigInt, Uint8Array, unescape, encodeURIComponent,
    fetch, AbortController, CustomEvent, navigator: {}, Blob,
  });
  vm.runInContext(KASGATE_PAY_AUTO_JS, context);
  return { api: window.KasGatePay, body, events, calls };
}

const CONFIG = { network: "kaspa:testnet-10", sandbox_enabled: true, script_url: "x", kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle", supported_rails: ["usdc:base"] };
function pendingSession(body, lockMs) {
  const now = Date.now();
  return {
    session_id: SID, status: "pending", network: "kaspa:testnet-10", merchant_id: body.merchant_id, item_name: body.item_name, sku: body.sku ?? null,
    origin_url: null, amount_usd: body.amount_usd, quoted_sompi: 33980000000, kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle",
    settlement_asset: "USDC", settlement_chain: "base", settlement_address: EVM_ADDR, rail: "USDC on base",
    deposit_address: SETTLED.deposit_address, demo: true, created_at: new Date(now).toISOString(), expires_at: new Date(now + 900000).toISOString(),
    settled_at: null, settlement_kind: null, txid: null, payout: null, receipt: null,
    order_id: body.order_id ?? null, invoice_id: body.invoice_id ?? null, line_items: body.line_items ?? null,
    rate_locked_at: new Date(now).toISOString(), rate_expires_at: new Date(now + lockMs).toISOString(), rate_lock_seconds: 900, reconciliation_status: "pending",
  };
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

test("auto.js: zero innerHTML, new data attributes and helpers match the library", () => {
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(/.test(KASGATE_PAY_AUTO_JS));
  for (const s of ["data-order-id", "data-invoice-id", "data-sku", "data-items", "Rate lock expired \u2014 refresh quote", "kasgate-pay:itemized-receipt", "tn10_sandbox"]) {
    assert.ok(KASGATE_PAY_AUTO_JS.includes(s) || KASGATE_PAY_AUTO_JS.includes(s.replace("\u2014", "\\u2014")), s);
  }
  assert.equal(KASGATE_PAY_ITEMIZED_RECEIPT_EVENT, "kasgate-pay:itemized-receipt");
  const { api } = loadAutoJsDom(() => [404, {}]);
  for (const n of [0, 1, 59, 60, 61, 899, 900, 5999, 6000, -1]) assert.equal(api.formatCountdown(n), formatCountdown(n), String(n));
  const parsed = api.parseItems(JSON.stringify(ITEMS));
  assert.equal(parsed.cents, 3398);
  assert.deepEqual(JSON.parse(JSON.stringify(parsed.items)), checkLineItems(ITEMS).value);
  for (const bad of ["{", "[]", JSON.stringify([{ name: "x", quantity: 0, unit_usd: "1" }]), JSON.stringify([{ name: "x", quantity: 1, unit_usd: "1", extra: 1 }]), "x".repeat(8001)]) {
    assert.equal(api.parseItems(bad), false, bad.slice(0, 40));
    assert.equal(parseLineItemsAttr(bad).ok, false);
  }
  assert.equal(api.parseItems(null), null);
  for (const kas of ["0.2", "1", "13.33333334", "339.8", "1000000"]) {
    assert.equal(api.platformFeeKas(kas), sompiToKas(platformFeeSompi(kasToSompi(kas))), kas);
  }
  const lib = buildItemizedReceipt(SETTLED);
  const js = JSON.parse(JSON.stringify(api.buildItemized(SETTLED)));
  assert.deepEqual(js, JSON.parse(JSON.stringify(lib)));
  assert.equal(api.buildItemized({ ...SETTLED, status: "pending" }), null);
});

test("auto.js: forwards order metadata, ticks the rate lock to 00:00 and offers a refresh", async () => {
  const { api, body, calls } = loadAutoJsDom((path, b) => {
    if (path === "/api/pay/config") return [200, CONFIG];
    if (path === "/api/pay/sessions") return [201, pendingSession(b, 1200)];
    return [200, pendingSession({ merchant_id: "demo-store", amount_usd: "33.98", order_id: "ORD-1001", invoice_id: "INV-77" }, 1200)];
  });
  assert.throws(() => api.openCheckout({ amount: "33.98", items: JSON.stringify(ITEMS.slice(0, 1)) }), /does not match/);
  assert.throws(() => api.openCheckout({ amount: "33.98", orderId: "<x>" }), /order-id/);
  assert.throws(() => api.openCheckout({ amount: "33.98", items: "{bad" }), /data-items/);
  api.openCheckout({ amount: "33.98", item: "Bundle", orderId: "ORD-1001", invoiceId: "INV-77", sku: "BNDL-1", items: JSON.stringify(ITEMS), customerRefundAddress: KAS_ADDR });
  try {
    await sleep(150);
    const create = calls.find((c) => c.path === "/api/pay/sessions");
    assert.equal(create.body.order_id, "ORD-1001");
    assert.equal(create.body.invoice_id, "INV-77");
    assert.equal(create.body.sku, "BNDL-1");
    assert.equal(create.body.customer_refund_address, KAS_ADDR);
    assert.equal(create.body.line_items.length, 2);
    const countdown = byAttr(body, "data-kasgate-countdown");
    assert.match(countdown.textContent, /^00:0[12]$/);
    assert.match(byAttr(body, "data-kasgate-locked-price").textContent, /\$33\.98 USD \u2192 33\.98 USDC \(1:1\)/);
    assert.equal(byAttr(body, "data-kasgate-order").textContent, "Order ORD-1001 \u00b7 Invoice INV-77");
    assert.ok(byAttr(body, "data-kasgate-refresh").hasAttribute("hidden"));
    await sleep(2300);
    assert.equal(countdown.textContent, "00:00");
    assert.equal(byAttr(body, "data-kasgate-rate-msg").textContent, "Rate lock expired. Refresh quote to continue.");
    assert.ok(!byAttr(body, "data-kasgate-refresh").hasAttribute("hidden"), "refresh button shown");
    assert.ok(byAttr(body, "data-kasgate-simulate").hasAttribute("disabled"), "expired quote cannot be paid");
    const before = calls.filter((c) => c.path === "/api/pay/sessions").length;
    byAttr(body, "data-kasgate-refresh").click();
    await sleep(150);
    assert.equal(calls.filter((c) => c.path === "/api/pay/sessions").length, before + 1, "refresh re-creates the quote");
  } finally {
    api.close();
  }
});

test("auto.js: a session echoing a different order_id is refused (fail closed)", async () => {
  const { api, body } = loadAutoJsDom((path, b) => {
    if (path === "/api/pay/config") return [200, CONFIG];
    return [201, { ...pendingSession(b, 900000), order_id: "SOMEONE-ELSE" }];
  });
  api.openCheckout({ amount: "33.98", orderId: "ORD-1001" });
  await sleep(150);
  const host = byAttr(body, "data-kasgate-pay-sheet");
  assert.match(host.shadow.textContent, /did not match this order/);
  api.close();
});

test("auto.js: renders the itemized receipt with a tn10_sandbox badge on settlement", async () => {
  const { api, body, events } = loadAutoJsDom((path, b) => {
    if (path === "/api/pay/config") return [200, CONFIG];
    return [201, { ...pendingSession(b, 900000), ...SETTLED, demo: true, deposit_address: SETTLED.deposit_address }];
  });
  api.openCheckout({ amount: "33.98", item: "Bundle", orderId: "ORD-1001", invoiceId: "INV-77", items: ITEMS });
  await sleep(1500);
  const card = byAttr(body, "data-kasgate-itemized-receipt");
  assert.ok(!card.hasAttribute("hidden"), "itemized receipt visible");
  const text = card.textContent;
  for (const s of ["rcpt_0001", "ORD-1001", "INV-77", "2 \u00d7 Sticker pack \u00b7 STK-5", "$9.98", "$33.98 USD", "339.80000000 KAS", "2.54850000 KAS", "337.25150000 KAS", "tn10_sandbox", "f".repeat(128), "Copy JSON", "Download JSON"]) {
    assert.ok(text.includes(s), "receipt shows " + s);
  }
  assert.ok(byAttr(body, "data-kasgate-sandbox-badge"));
  const ev = events.find((e) => e.type === "kasgate-pay:itemized-receipt");
  assert.equal(ev.detail.itemized_receipt.receipt_id, "rcpt_0001");
  assert.equal(ev.detail.demo, undefined, "signed live receipt");
  api.close();
});

const GW_ITEMIZED = {
  scheme: "kasgate-pay-itemized-receipt-v1",
  network: "kaspa:testnet-10",
  key_id: "a".repeat(64),
  receipt_id: "rcpt_" + "9".repeat(32),
  session_id: SID,
  order_id: "ORD-1001",
  invoice_id: "INV-77",
  issued_at_utc: "2026-12-12T00:05:00Z",
  line_items: ITEMS,
  gross_usd: "33.98",
  kas_amount: "339.80000000",
  kas_usd_rate: "0.10000000",
  rate_locked_at: "2026-12-12T00:00:00Z",
  platform_fee_kas: "5.09700000",
  net_settlement_kas: "334.70300000",
  kas_tx_id: null,
  settlement_tx_hash: "d".repeat(64),
  settlement_mode: "tn10_sandbox",
  payment_kind: "pay",
  signature: "f".repeat(128),
};

test("verbatim receipt export: raw gateway itemized_receipt is returned unchanged (keys, values, order)", () => {
  const raw = rawItemizedReceipt({ ...SETTLED, itemized_receipt: GW_ITEMIZED });
  assert.equal(raw, GW_ITEMIZED);
  assert.deepEqual(Object.keys(JSON.parse(verbatimReceiptJson(raw))), Object.keys(GW_ITEMIZED));
  assert.deepEqual(JSON.parse(verbatimReceiptJson(raw)), GW_ITEMIZED);
  assert.equal(rawItemizedReceipt(SETTLED), null);
  assert.equal(rawItemizedReceipt({ itemized_receipt: [1] }), null);
  const view = buildItemizedReceipt({ ...SETTLED, itemized_receipt: GW_ITEMIZED });
  assert.equal(view.kas_amount, "339.8");
  assert.equal(view.settlement_tx_hash, "d".repeat(64));
  assert.equal(view.issued_at_utc, "2026-12-12T00:05:00Z");
});

test("auto.js: the itemized event carries the gateway receipt verbatim and demo receipts carry none", async () => {
  const settled = { ...SETTLED, itemized_receipt: GW_ITEMIZED, settlement_mode: "tn10_sandbox", kas_tx_id: null, settlement_tx_hash: "d".repeat(64) };
  const { api, body, events } = loadAutoJsDom((path, b) => {
    if (path === "/api/pay/config") return [200, CONFIG];
    return [201, { ...pendingSession(b, 900000), ...settled, demo: false, deposit_address: SETTLED.deposit_address }];
  });
  api.openCheckout({ amount: "33.98", item: "Bundle", orderId: "ORD-1001", invoiceId: "INV-77", items: ITEMS });
  await sleep(1500);
  const ev = events.find((e) => e.type === "kasgate-pay:itemized-receipt");
  assert.ok(ev, "itemized event dispatched");
  assert.equal(JSON.stringify(ev.detail.raw_itemized_receipt), JSON.stringify(GW_ITEMIZED));
  assert.equal(JSON.stringify(Object.keys(ev.detail.raw_itemized_receipt)), JSON.stringify(Object.keys(GW_ITEMIZED)));
  assert.ok(byAttr(body, "data-kasgate-sandbox-badge"), "tn10_sandbox badge from settlement_mode");
  api.close();
  const src = KASGATE_PAY_AUTO_JS;
  assert.match(src, /copyText\(verbatimJson\(st\.itemizedRaw\)/, "copy exports the raw receipt");
  assert.match(src, /downloadJson\(st\.itemizedRaw,/, "download exports the raw receipt");
});

test("L1: receipt line items follow the gateway limits (100 lines, qty 1,000,000, unit >= 0.00) and are validated per line", () => {
  const lines = Array.from({ length: 60 }, (_, i) => ({ name: "Item " + i, quantity: i === 0 ? 50000 : 1, unit_usd: i === 1 ? "0.00" : "1.50" }));
  lines.push({ name: "Bad qty", quantity: 1_000_001, unit_usd: "1.00" });
  lines.push({ name: "Negative", quantity: 1, unit_usd: "-1.00" });
  const parsed = parseReceiptLineItems(lines);
  assert.equal(parsed.length, 60);
  assert.equal(parsed[0].quantity, 50000);
  assert.equal(parsed[1].unit_usd, "0.00");
  const view = buildItemizedReceipt({ ...SETTLED, line_items: lines });
  assert.equal(view.line_items.length, 60);
  assert.equal(view.line_items[0].quantity, 50000);
  assert.equal(view.line_items[1].unit_usd, "0.00");
  const many = parseReceiptLineItems(Array.from({ length: 120 }, (_, i) => ({ name: "L" + i, quantity: 1_000_000, unit_usd: "0" })));
  assert.equal(many.length, 100);
  assert.equal(many[0].unit_usd, "0.00");
  // Checkout creation limits stay strict.
  assert.equal(checkLineItems(lines.slice(0, 60)).ok, false);
});
