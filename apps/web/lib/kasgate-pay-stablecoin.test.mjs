import { EXCHANGE_PAY_COPY } from "./exchange-pay-copy.ts";
import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { getRail } from "./kasgate-pay.ts";
import { KASGATE_PAY_AUTO_JS } from "./kasgate-pay-auto-js.ts";
import { KASPA_BRAND_SOURCE_URL, KASPA_COIN_CIRCLE, KASPA_COIN_PATH, KASPA_COIN_VIEWBOX, KASPA_GREEN } from "./kaspa-brand.ts";
import {
  BETA_CAPS,
  betaCapsNotice,
  CHECKOUT_RAILS,
  SELECTABLE_CHECKOUT_RAILS,
  checkoutCapError,
  checkPaymentSubmit,
  checkQuoteRequest,
  checkSettlementCreate,
  describeSwapStatus,
  formatSompiAsKas,
  isCheckoutRailId,
  isValidSettlementId,
  LIFECYCLE_STEPS,
  parseStablecoinConfig,
  parseStablecoinQuote,
  parseStablecoinSettlement,
  protocolFeeSompi,
  settlementHashes,
  swapSpreadSompi,
  SWAP_SPREAD_BUFFER_BPS,
  stablecoinErrorText,
  STABLECOIN_ERROR_TEXT,
  SWAP_STATUSES,
  toSompi,
  twoOutputBreakdown,
  validateBuyerRefundAddress,
  validatePayoutAddress,
} from "./kasgate-pay-stablecoin.ts";
import { platformFeeSompi } from "./kasgate-pay.ts";
import { closableFromLabel } from "./channels.ts";
import {
  STABLECOIN_CONFIG_CORS,
  stablecoinConfig,
  stablecoinCreateSettlement,
  stablecoinQuote,
  stablecoinReadSettlement,
  stablecoinSubmitPayment,
  stablecoinSyncSettlement,
} from "./server/pay-stablecoin-proxy.ts";

const SID = "pay_" + "0123456789abcdef".repeat(2);
const SETTLEMENT_ID = "3f2b8c1e-6d4a-4b7e-9c21-5a8f0e7d6c4b";
const EVM = getRail("usdc:base").sampleAddress;
const TRON = getRail("usdt:trc20").sampleAddress;
const BUYER = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";
const DEPOSIT = "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk";
const TREASURY = "kaspatest:qpp4pfqlztd9phu9smstamuydskst3ahdah7gdl70jqnfpn5glf36wp0u4dzn";
const TXID = "ab".repeat(32);
const PAYOUT_HASH = "0x" + "cd".repeat(32);
const TOKEN = "kgs_" + "t".repeat(32);
const GW = "http://gw.internal:8000";
const X = 50_241_206_031n;
const F = 753_618_091n;

const CONFIG = {
  enabled: true, network: "kaspa:testnet-10", provider_mode: "mock", rails: ["base:usdc", "tron:usdt"], fee_bearer: "buyer",
  platform_fee_bps: 150, platform_fee_min_sompi: 20000000, partner_commission_bps: 0, max_spread_bps: 200,
  beta_max_checkout_usd: "250", beta_daily_merchant_cap_usd: "2500", beta_daily_global_cap_usd: "10000",
};
const QUOTE = {
  provider: "mock", rail: "base:usdc", fee_bearer: "buyer", merchant_payout_usd: "49.990000", swap_input_sompi: Number(X), protocol_fee_sompi: Number(F),
  total_buyer_sompi: Number(X + F), implied_kas_usd: "0.0995", oracle_kas_usd: "0.1", oracle_sources_used: 3, oracle_dispersion_bps: 4, spread_bps: 50,
  partner_commission_bps: 0, min_amount_kas: "5", max_amount_kas: "5000000", treasury_address: TREASURY, valid_until: new Date(Date.now() + 600000).toISOString(),
};
function settlement(over = {}) {
  const now = new Date().toISOString();
  return {
    id: SETTLEMENT_ID, pay_order_id: "11111111-2222-4333-8444-555555555555", session_id: SID, network: "kaspa:testnet-10", rail: "base:usdc", provider: "mock",
    status: "waiting", provider_status: "waiting", fee_bearer: "buyer", merchant_payout_usd: "49.990000", merchant_payout_address: EVM, buyer_refund_address: BUYER,
    swap_deposit_address: DEPOSIT, treasury_address: TREASURY, swap_input_sompi: Number(X), protocol_fee_sompi: Number(F), total_buyer_sompi: Number(X + F),
    outputs: [
      { role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) },
      { role: "protocol_fee", address: TREASURY, amount_sompi: Number(F) },
    ],
    oracle_kas_usd: "0.1", oracle_sources_used: 3, oracle_dispersion_bps: 4, spread_bps: 50, rate_id: "r1", quote_expires_at: new Date(Date.now() + 600000).toISOString(),
    buyer_kas_txid: null, swap_order_id: "mock-1", swap_tx_hash: null, merchant_stablecoin_tx_hash: null, receipt: null, error_code: null, error_message: null,
    created_at: now, updated_at: now, settled_at: null, ...over,
  };
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------- library

test("rails: Direct KAS and USDC on Base are selectable; the retired tron:usdt stays readable", () => {
  assert.deepEqual(CHECKOUT_RAILS.map((r) => r.id), ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt", "tron:usdt"]);
  assert.deepEqual(SELECTABLE_CHECKOUT_RAILS.map((r) => r.id), ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"]);
  assert.deepEqual(SELECTABLE_CHECKOUT_RAILS.map((r) => r.label), ["Direct KAS", "USDC on Base", "USDT on Base", "USDT on BNB Smart Chain", "USDT on Solana"]);
  assert.equal(validatePayoutAddress("base:usdt", EVM).ok, true);
  assert.equal(validatePayoutAddress("base:usdt", "0x" + "0".repeat(40)).ok, false);
  assert.equal(validatePayoutAddress("bnb:usdt", EVM).ok, true);
  assert.equal(validatePayoutAddress("solana:usdt", getRail("usdt:solana").sampleAddress).ok, true);
  assert.equal(validatePayoutAddress("solana:usdt", EVM).ok, false);
  assert.ok(isCheckoutRailId("tron:usdt") && !isCheckoutRailId("usdt:trc20") && !isCheckoutRailId("solana:usdc"));
});

test("swap lifecycle: every status maps to a step, tone and copy; verifying / hold are a KYC/AML hold", () => {
  const steps = { created: 0, waiting: 0, confirming: 1, exchanging: 2, sending: 3, finished: 5, refunded: -1, expired: -1, failed: -1 };
  for (const s of SWAP_STATUSES) {
    const v = describeSwapStatus(s, s);
    assert.equal(v.step, steps[s], s);
    assert.equal(v.terminal, ["finished", "refunded", "expired", "failed"].includes(s), s);
    assert.ok(v.title && v.detail, s);
    assert.equal(v.hold, false, s);
  }
  for (const raw of ["verifying", "hold", " VERIFYING "]) {
    const v = describeSwapStatus("confirming", raw);
    assert.equal(v.hold, true);
    assert.equal(v.tone, "hold");
    assert.match(v.title, /KYC\/AML/);
  }
  assert.equal(describeSwapStatus("exchanging", "verifying").hold, false);
  assert.equal(describeSwapStatus("bogus").status, "waiting");
  assert.deepEqual(LIFECYCLE_STEPS.map((s) => s.status), ["waiting", "confirming", "exchanging", "sending", "finished"]);
  assert.equal(describeSwapStatus("refunded").tone, "warning");
  assert.equal(describeSwapStatus("failed").tone, "danger");
  assert.equal(describeSwapStatus("finished").tone, "success");
});

test("protocol fee: exact ceil(bps of X), waived below the 0.2 KAS minimum", () => {
  assert.equal(protocolFeeSompi(1_000_000_000n, 150), 0n); // 15M < 0.2 KAS: waived, no Output 2
  assert.equal(protocolFeeSompi(1_333_333_334n, 150), 20_000_001n);
  assert.equal(protocolFeeSompi(X, 150), F);
  assert.equal(protocolFeeSompi(10_000n, 150, 0n), 150n);
  assert.equal(protocolFeeSompi(10_001n, 150, 0n), 151n);
  assert.throws(() => protocolFeeSompi(0n));
});

test("2-output breakdown: X + F = total, fee rule and KAS / sompi formatting", () => {
  const b = twoOutputBreakdown(String(X), String(F), String(X + F), 150);
  assert.ok(b && b.consistent && !b.feeIsMinimum);
  assert.equal(b.swapInputKas, "502.41206031");
  assert.equal(b.protocolFeeKas, "7.53618091");
  assert.equal(b.totalKas, "509.94824122");
  const waived = twoOutputBreakdown(500_000_000, 0, 500_000_000);
  assert.ok(waived.consistent && !waived.feeIsMinimum);
  assert.equal(twoOutputBreakdown(500_000_000, 20_000_000, 520_000_000).consistent, false);
  assert.equal(twoOutputBreakdown(X, F + 1n, X + F + 1n, 150).consistent, false);
  assert.equal(twoOutputBreakdown(X, F, X + F + 1n, 150).consistent, false);
  assert.equal(twoOutputBreakdown(0, 0, 0), null);
  assert.equal(formatSompiAsKas(123_456_789_000_000n), "1,234,567.89");
  assert.equal(toSompi("9007199254740993"), 9007199254740993n);
  assert.equal(toSompi(2 ** 60), null);
  assert.equal(toSompi(-1), null);
  assert.equal(toSompi("01"), null);
});

test("Stablecoin limits: $250 per checkout, $2,500 per merchant per day, $10,000 global per day", () => {
  assert.equal(betaCapsNotice(), "Stablecoin limits: $250 per checkout, $2,500 per merchant per day, $10,000 global per day.");
  assert.deepEqual(BETA_CAPS, { checkoutUsd: "250", merchantDailyUsd: "2500", globalDailyUsd: "10000" });
  assert.equal(checkoutCapError("250"), null);
  assert.equal(checkoutCapError("250.000001") !== null, true);
  assert.match(checkoutCapError("300"), /\$250 per checkout/);
  assert.match(checkoutCapError("0"), /positive/);
  assert.equal(checkoutCapError("120", { checkoutUsd: "100", merchantDailyUsd: "1", globalDailyUsd: "1" }) !== null, true);
});

test("payout address: strict per rail (EVM checksum, no zero address; TRON Base58Check)", () => {
  assert.deepEqual(validatePayoutAddress("base:usdc", EVM), { ok: true, value: EVM });
  assert.equal(validatePayoutAddress("base:usdc", "0x" + "0".repeat(40)).ok, false);
  assert.equal(validatePayoutAddress("base:usdc", EVM.slice(0, 3) + (EVM[3] === "8" ? "9" : "8") + EVM.slice(4)).ok, false);
  assert.equal(validatePayoutAddress("base:usdc", " " + EVM).ok, false);
  assert.equal(validatePayoutAddress("base:usdc", TRON).ok, false);
  assert.deepEqual(validatePayoutAddress("tron:usdt", TRON), { ok: true, value: TRON });
  assert.equal(validatePayoutAddress("tron:usdt", TRON.slice(0, -1) + (TRON.endsWith("Y") ? "Z" : "Y")).ok, false);
  assert.equal(validatePayoutAddress("tron:usdt", EVM).ok, false);
});

test("buyer_refund_address: checksummed kaspatest:, lower-cased, never treasury or deposit, never mainnet", () => {
  assert.deepEqual(validateBuyerRefundAddress(BUYER), { ok: true, value: BUYER });
  assert.deepEqual(validateBuyerRefundAddress("  " + BUYER.toUpperCase() + " "), { ok: true, value: BUYER });
  assert.match(validateBuyerRefundAddress("").error, /refund address/);
  assert.match(validateBuyerRefundAddress("kaspa:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5").error, /testnet-10/);
  assert.match(validateBuyerRefundAddress(BUYER.slice(0, -1) + "q").error, /checksum/);
  assert.match(validateBuyerRefundAddress(TREASURY, { treasuryAddress: TREASURY }).error, /never the KasGate treasury/);
  assert.match(validateBuyerRefundAddress(DEPOSIT, { depositAddress: DEPOSIT.toUpperCase() }).error, /swap deposit/);
  assert.equal(validateBuyerRefundAddress(EVM).ok, false);
});

test("proxy request validation: whitelisted fields, schema patterns", () => {
  assert.deepEqual(checkQuoteRequest({ settlement_rail: "base:usdc", merchant_payout_usd: "49.99" }).value, { settlement_rail: "base:usdc", merchant_payout_usd: "49.99" });
  assert.equal(checkQuoteRequest({ settlement_rail: "tron:usdt", merchant_payout_usd: "49.99" }).ok, false, "retired tron:usdt is refused for new quotes");
  for (const bad of [null, [], { settlement_rail: "base:usdc" }, { settlement_rail: "usdc:base", merchant_payout_usd: "1" }, { settlement_rail: "base:usdc", merchant_payout_usd: "1.1234567" },
    { settlement_rail: "base:usdc", merchant_payout_usd: "0" }, { settlement_rail: "base:usdc", merchant_payout_usd: "01" }, { settlement_rail: "base:usdc", merchant_payout_usd: "1", extra: 1 }]) {
    assert.equal(checkQuoteRequest(bad).ok, false, JSON.stringify(bad));
  }
  const create = { session_id: SID, settlement_rail: "base:usdc", merchant_payout_address: EVM, buyer_refund_address: BUYER.toUpperCase() };
  assert.deepEqual(checkSettlementCreate(create).value, { ...create, buyer_refund_address: BUYER });
  assert.equal(checkSettlementCreate({ ...create, session_id: "pay_x" }).ok, false);
  assert.equal(checkSettlementCreate({ ...create, settlement_rail: "tron:usdt", merchant_payout_address: TRON }).ok, false, "retired tron:usdt is refused for new settlements");
  assert.equal(checkSettlementCreate({ ...create, merchant_payout_address: TRON }).ok, false);
  assert.equal(checkSettlementCreate({ ...create, buyer_refund_address: EVM }).ok, false);
  assert.equal(checkSettlementCreate({ ...create, treasury: TREASURY }).ok, false);
  assert.deepEqual(checkPaymentSubmit({ buyer_kas_txid: TXID.toUpperCase() }).value, { buyer_kas_txid: TXID });
  assert.equal(checkPaymentSubmit({ buyer_kas_txid: "ab" }).ok, false);
  assert.equal(checkPaymentSubmit({ buyer_kas_txid: TXID, x: 1 }).ok, false);
  assert.ok(isValidSettlementId(SETTLEMENT_ID) && !isValidSettlementId(SETTLEMENT_ID.toUpperCase()) && !isValidSettlementId("../x"));
});

test("response parsers: config, quote and settlement invariants fail closed", () => {
  const cfg = parseStablecoinConfig(CONFIG);
  assert.deepEqual(cfg.caps, { checkoutUsd: "250", merchantDailyUsd: "2500", globalDailyUsd: "10000" });
  assert.equal(cfg.platform_fee_min_sompi, 20_000_000n);
  assert.equal(parseStablecoinConfig({ ...CONFIG, provider_mode: "x" }), null);
  assert.equal(parseStablecoinConfig({ ...CONFIG, rails: ["base:usdc", "sol:usdc"] }), null);
  const q = parseStablecoinQuote(QUOTE);
  assert.equal(q.total_buyer_sompi, X + F);
  assert.equal(parseStablecoinQuote({ ...QUOTE, total_buyer_sompi: Number(X + F) + 1 }), null);
  assert.equal(parseStablecoinQuote({ ...QUOTE, treasury_address: EVM }), null);
  assert.equal(parseStablecoinQuote({ ...QUOTE, fee_bearer: "merchant" }), null);
  const s = parseStablecoinSettlement(settlement({ swap_input_sompi: String(X), protocol_fee_sompi: String(F), total_buyer_sompi: String(X + F) }));
  assert.equal(s.swap_input_sompi, X);
  assert.equal(parseStablecoinSettlement(settlement({ swap_deposit_address: TREASURY, outputs: undefined })), null);
  assert.equal(parseStablecoinSettlement(settlement({ outputs: [settlement().outputs[1], settlement().outputs[0]] })), null);
  assert.equal(parseStablecoinSettlement(settlement({ outputs: [{ ...settlement().outputs[0], amount_sompi: 1 }, settlement().outputs[1]] })), null);
  assert.equal(parseStablecoinSettlement(settlement({ status: "verifying" })), null);
  assert.equal(parseStablecoinSettlement(settlement({ buyer_kas_txid: "zz" })), null);
  assert.equal(parseStablecoinSettlement(settlement({ merchant_stablecoin_tx_hash: PAYOUT_HASH })).merchant_stablecoin_tx_hash, PAYOUT_HASH);
});

test("3-hash view + provider order id: buyer txid, order id, provider deposit (payin) tx, merchant payout; Pending until known", () => {
  const rows = settlementHashes({ rail: "base:usdc", buyer_kas_txid: TXID, swap_order_id: "mock-abc123", swap_tx_hash: TXID, merchant_stablecoin_tx_hash: null });
  assert.deepEqual(rows.map((r) => r.key), ["buyer_kas_txid", "swap_order_id", "swap_tx_hash", "merchant_stablecoin_tx_hash"]);
  assert.equal(rows[0].short, TXID.slice(0, 10) + "…" + TXID.slice(-8));
  assert.equal(rows[1].label, "Swap provider order ID");
  assert.equal(rows[1].value, "mock-abc123");
  assert.equal(rows[2].label + " · " + rows[2].chain, "Provider deposit (payin) tx · Kaspa");
  assert.notEqual(rows[2].label, rows[0].label);
  assert.equal(rows[3].short, "Pending");
  assert.equal(rows[3].chain, "USDC on Base");
  assert.equal(settlementHashes({ rail: "tron:usdt", buyer_kas_txid: null, swap_order_id: "x", swap_tx_hash: null, merchant_stablecoin_tx_hash: null })[3].chain, "USDT on TRC20");
  assert.match(stablecoinErrorText("swap_cap_exceeded", "x"), /stablecoin limit/);
  assert.equal(stablecoinErrorText("__proto__", "fallback"), "fallback");
});

// ---------------------------------------------------------------- proxy

function fakeFetch(status, body, headers = { "content-type": "application/json" }) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers });
  };
  return { impl, calls };
}
const post = (body) => new Request("http://web.test/api", { method: "POST", body: typeof body === "string" ? body : JSON.stringify(body), headers: { "content-type": "application/json" } });

test("proxy: GET /config is public (no Authorization), CORS *, redirects refused, shape-validated", async () => {
  const f = fakeFetch(200, CONFIG);
  const res = await stablecoinConfig({ baseUrl: GW, fetchImpl: f.impl });
  assert.equal(res.status, 200);
  assert.equal(f.calls[0].url, GW + "/v1/pay/stablecoin/config");
  assert.equal(f.calls[0].init.headers.Authorization, undefined);
  assert.equal(f.calls[0].init.redirect, "error");
  assert.equal(f.calls[0].init.cache, "no-store");
  assert.equal(res.headers.get("access-control-allow-origin"), STABLECOIN_CONFIG_CORS["Access-Control-Allow-Origin"]);
  assert.equal(res.headers.get("cache-control"), "no-store");
  const bad = await stablecoinConfig({ baseUrl: GW, fetchImpl: fakeFetch(200, { enabled: "yes" }).impl });
  assert.equal(bad.status, 502);
  assert.equal(bad.headers.get("access-control-allow-origin"), "*");
  const redirect = await stablecoinConfig({ baseUrl: GW, fetchImpl: fakeFetch(302, "", { location: "http://evil" }).impl });
  assert.equal(redirect.status, 502);
  assert.ok(!(await redirect.text()).includes("gw.internal"));
});

test("proxy: quote forwards only validated fields with the merchant session; bad bodies never reach the gateway", async () => {
  const f = fakeFetch(200, QUOTE);
  const res = await stablecoinQuote(post({ settlement_rail: "base:usdc", merchant_payout_usd: "49.99" }), TOKEN, { baseUrl: GW, fetchImpl: f.impl });
  assert.equal(res.status, 200);
  assert.equal(f.calls[0].url, GW + "/v1/pay/stablecoin/quote");
  assert.equal(f.calls[0].init.method, "POST");
  assert.equal(f.calls[0].init.headers.Authorization, "Bearer " + TOKEN);
  assert.deepEqual(JSON.parse(f.calls[0].init.body), { settlement_rail: "base:usdc", merchant_payout_usd: "49.99" });
  const data = await res.json();
  assert.equal(data.swap_input_sompi, String(X));
  const none = fakeFetch(200, QUOTE);
  for (const body of ["{", JSON.stringify({ settlement_rail: "base:usdc", merchant_payout_usd: "49.99", extra: true }), JSON.stringify({ settlement_rail: "eth:usdc", merchant_payout_usd: "1" })]) {
    const r = await stablecoinQuote(post(body), TOKEN, { baseUrl: GW, fetchImpl: none.impl });
    assert.ok(r.status === 400 || r.status === 422, body);
  }
  assert.equal(none.calls.length, 0);
  const big = await stablecoinQuote(post("x".repeat(9000)), TOKEN, { baseUrl: GW, fetchImpl: none.impl });
  assert.equal(big.status, 400);
});

test("proxy: gateway error codes pass through, 5xx details stay hidden, 401 means signed out", async () => {
  const cap = await stablecoinQuote(post({ settlement_rail: "base:usdc", merchant_payout_usd: "49.99" }), TOKEN, {
    baseUrl: GW, fetchImpl: fakeFetch(422, { error: "swap_cap_exceeded", message: "daily merchant cap reached" }).impl,
  });
  assert.equal(cap.status, 422);
  assert.equal((await cap.json()).code, "swap_cap_exceeded");
  const boom = await stablecoinQuote(post({ settlement_rail: "base:usdc", merchant_payout_usd: "49.99" }), TOKEN, {
    baseUrl: GW, fetchImpl: fakeFetch(500, { detail: "Traceback at /srv/app.py" }).impl,
  });
  assert.equal(boom.status, 502);
  assert.ok(!(await boom.text()).includes("Traceback"));
  const out = await stablecoinReadSettlement(SETTLEMENT_ID, TOKEN, { baseUrl: GW, fetchImpl: fakeFetch(401, { detail: "invalid" }).impl });
  assert.equal(out.status, 401);
  const quoteBad = await stablecoinQuote(post({ settlement_rail: "base:usdc", merchant_payout_usd: "49.99" }), TOKEN, {
    baseUrl: GW, fetchImpl: fakeFetch(200, { ...QUOTE, protocol_fee_sompi: 1 }).impl,
  });
  assert.equal(quoteBad.status, 502);
});

test("proxy: settlement create / read / payment / sync paths, ids and response matching", async () => {
  const create = fakeFetch(201, settlement());
  const body = { session_id: SID, settlement_rail: "base:usdc", merchant_payout_address: EVM, buyer_refund_address: BUYER };
  const res = await stablecoinCreateSettlement(post(body), TOKEN, { baseUrl: GW, fetchImpl: create.impl });
  assert.equal(res.status, 201);
  assert.equal(create.calls[0].url, GW + "/v1/pay/stablecoin/settlements");
  assert.deepEqual(JSON.parse(create.calls[0].init.body), body);
  const wrongSession = await stablecoinCreateSettlement(post(body), TOKEN, { baseUrl: GW, fetchImpl: fakeFetch(201, settlement({ session_id: "pay_" + "f".repeat(32) })).impl });
  assert.equal(wrongSession.status, 502);
  const wrongRail = await stablecoinCreateSettlement(post(body), TOKEN, { baseUrl: GW, fetchImpl: fakeFetch(201, settlement({ rail: "tron:usdt", merchant_payout_address: TRON })).impl });
  assert.equal(wrongRail.status, 502);

  const read = fakeFetch(200, settlement());
  assert.equal((await stablecoinReadSettlement(SETTLEMENT_ID, TOKEN, { baseUrl: GW, fetchImpl: read.impl })).status, 200);
  assert.equal(read.calls[0].url, GW + "/v1/pay/stablecoin/settlements/" + SETTLEMENT_ID);
  assert.equal(read.calls[0].init.method, "GET");
  const otherId = await stablecoinReadSettlement(SETTLEMENT_ID, TOKEN, { baseUrl: GW, fetchImpl: fakeFetch(200, settlement({ id: "00000000-0000-4000-8000-000000000000" })).impl });
  assert.equal(otherId.status, 502);
  const never = fakeFetch(200, settlement());
  assert.equal((await stablecoinReadSettlement("../../v1/admin", TOKEN, { baseUrl: GW, fetchImpl: never.impl })).status, 400);
  assert.equal((await stablecoinSyncSettlement("nope", TOKEN, { baseUrl: GW, fetchImpl: never.impl })).status, 400);
  assert.equal((await stablecoinSubmitPayment("nope", post({ buyer_kas_txid: TXID }), TOKEN, { baseUrl: GW, fetchImpl: never.impl })).status, 400);
  assert.equal(never.calls.length, 0);

  const pay = fakeFetch(200, settlement({ buyer_kas_txid: TXID, status: "confirming", provider_status: "verifying" }));
  const paid = await stablecoinSubmitPayment(SETTLEMENT_ID, post({ buyer_kas_txid: TXID.toUpperCase() }), TOKEN, { baseUrl: GW, fetchImpl: pay.impl });
  assert.equal(paid.status, 200);
  assert.equal(pay.calls[0].url, GW + "/v1/pay/stablecoin/settlements/" + SETTLEMENT_ID + "/payment");
  assert.deepEqual(JSON.parse(pay.calls[0].init.body), { buyer_kas_txid: TXID });
  const sync = fakeFetch(200, settlement({ buyer_kas_txid: TXID, swap_tx_hash: TXID, merchant_stablecoin_tx_hash: PAYOUT_HASH, status: "finished", provider_status: "finished" }));
  assert.equal((await stablecoinSyncSettlement(SETTLEMENT_ID, TOKEN, { baseUrl: GW, fetchImpl: sync.impl })).status, 200);
  assert.equal(sync.calls[0].url, GW + "/v1/pay/stablecoin/settlements/" + SETTLEMENT_ID + "/sync");
  assert.equal(sync.calls[0].init.method, "POST");
});

// ---------------------------------------------------------------- official Kaspa coin brand mark

test("brand: official Kaspa coin geometry (kaspa.org brand kit) replaces the hexagon-K in auto.js", () => {
  assert.equal(KASPA_BRAND_SOURCE_URL, "https://kaspa.org/assets/svg/kaspa-icon-green.svg");
  assert.equal(KASPA_GREEN.toLowerCase(), "#70c7ba");
  assert.ok(KASPA_COIN_PATH.startsWith("M149.42,76.34c-2.8-6.76") && KASPA_COIN_PATH.endsWith("4.73,31.98-4.73,31.96Z"));
  assert.deepEqual({ ...KASPA_COIN_CIRCLE }, { cx: 98.52, cy: 98.43, r: 41.03 });
  assert.ok(KASGATE_PAY_AUTO_JS.includes(KASPA_COIN_PATH));
  assert.ok(KASGATE_PAY_AUTO_JS.includes('"' + KASPA_COIN_VIEWBOX + '"'));
  assert.ok(!KASGATE_PAY_AUTO_JS.includes("M12 2 21 7v10l-9 5-9-5V7z"));
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(/.test(KASGATE_PAY_AUTO_JS));
});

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
const byAttr = (root, name) => findAll(root, (n) => n.hasAttribute(name))[0];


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
    fetch, AbortController, CustomEvent, navigator: {}, Blob, TextEncoder,
  });
  vm.runInContext(KASGATE_PAY_AUTO_JS, context);
  return { api: window.KasGatePay, body, events, calls };
}
const PAY_CONFIG = { network: "kaspa:testnet-10", sandbox_enabled: true, script_url: "x", kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle", supported_rails: ["usdc:base"] };
function paySession(reqBody, demo) {
  const now = Date.now();
  return {
    session_id: SID, status: "pending", network: "kaspa:testnet-10", merchant_id: reqBody.merchant_id, item_name: reqBody.item_name, sku: null, origin_url: null,
    amount_usd: reqBody.amount_usd, quoted_sompi: 49990000000, kas_usd_rate: "0.10000000", kas_usd_rate_source: "oracle", settlement_asset: "USDC",
    settlement_chain: "base", settlement_address: EVM, rail: "USDC on base", deposit_address: DEPOSIT, demo, created_at: new Date(now).toISOString(),
    expires_at: new Date(now + 900000).toISOString(), settled_at: null, settlement_kind: null, txid: null, payout: null, receipt: null,
    order_id: null, invoice_id: null, line_items: null, rate_locked_at: new Date(now).toISOString(), rate_expires_at: new Date(now + 900000).toISOString(),
    rate_lock_seconds: 900, reconciliation_status: "pending",
  };
}
const sheetOf = (body) => findAll(body, (n) => n.hasAttribute("data-kasgate-pay-sheet"))[0];
const railBtn = (root, id) => findAll(root, (n) => n.getAttribute("data-kasgate-rail") === id)[0];

test("auto.js: helper parity with the library (lifecycle, refund address, fee, settlement checks)", () => {
  const { api } = loadAutoJs(() => [404, {}]);
  assert.deepEqual([...api.stablecoinRails], ["direct:kas", "base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"]);
  for (const s of SWAP_STATUSES) for (const raw of [s, "verifying", "hold", null]) {
    const a = api.describeSwap(s, raw);
    const b = describeSwapStatus(s, raw);
    // Titles differ on purpose (buyer-facing "your payment" vs the merchant dashboard); state must match.
    assert.deepEqual([a.step, a.hold, a.terminal, a.tone], [b.step, b.hold, b.terminal, b.tone], s + "/" + raw);
  }
  for (const v of [BUYER, BUYER.toUpperCase(), "", "kaspa:qr22", BUYER.slice(0, -1) + "q", EVM]) {
    assert.equal(api.checkRefundAddress(v).ok, validateBuyerRefundAddress(v).ok, v);
  }
  assert.equal(api.checkRefundAddress(TREASURY, TREASURY).ok, false);
  assert.equal(api.checkRefundAddress(DEPOSIT, null, DEPOSIT).ok, false);
  for (const x of [1_000_000_000n, 1_333_333_334n, X]) assert.equal(api.stablecoinFeeSompi(String(x)), protocolFeeSompi(x).toString());
  assert.ok(api.checkStablecoinSettlement(settlement(), { sessionId: SID, rail: "base:usdc" }));
  assert.equal(api.checkStablecoinSettlement(settlement({ total_buyer_sompi: 1 }), {}), null);
  assert.equal(api.checkStablecoinSettlement(settlement({ swap_deposit_address: TREASURY, outputs: undefined }), {}), null);
  assert.equal(api.checkStablecoinSettlement(settlement(), { sessionId: "pay_" + "f".repeat(32) }), null);
  assert.equal(api.stablecoinEndpoint(), "https://kasgate.test/api/pay/stablecoin");
});

test("auto.js: KAS action buttons in the checkout carry the official Kaspa coin mark (createElementNS)", () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  const marks = findAll(sheetOf(body), (n) => n.tagName === "SVG" && n.hasAttribute("data-kaspa-coin-mark"));
  assert.ok(marks.length >= 2);
  const svg = marks[0];
  assert.equal(svg.ns, "http://www.w3.org/2000/svg");
  assert.equal(svg.getAttribute("viewBox"), KASPA_COIN_VIEWBOX);
  const path = svg.children.find((c) => c.tagName === "PATH");
  assert.equal(path.getAttribute("d"), KASPA_COIN_PATH);
  assert.equal(path.getAttribute("fill"), KASPA_GREEN);
  assert.equal(svg.children.find((c) => c.tagName === "CIRCLE").getAttribute("r"), "41.03");
  api.close();
});

test("auto.js: live stablecoin checkout: rail switch, refund validation, quote, 2 outputs, payment, AML hold, finished with 3 hashes", async () => {
  let syncs = 0;
  const { api, body, calls, events } = loadAutoJs((path, reqBody, method) => {
    if (path === "/api/pay/config") return [200, PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, false)];
    if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, false)];
    if (path === "/api/pay/stablecoin/config") return [200, CONFIG];
    if (path === "/api/pay/stablecoin/quote") return [200, QUOTE];
    if (path === "/api/pay/stablecoin/settlements" && method === "POST") return [201, settlement({ buyer_refund_address: reqBody.buyer_refund_address })];
    if (path.endsWith("/payment")) return [200, settlement({ buyer_kas_txid: reqBody.buyer_kas_txid, status: "confirming", provider_status: "verifying" })];
    if (path.endsWith("/sync")) {
      syncs++;
      return [200, settlement({ buyer_kas_txid: TXID, swap_tx_hash: TXID, merchant_stablecoin_tx_hash: PAYOUT_HASH, status: "finished", provider_status: "finished", settled_at: new Date().toISOString() })];
    }
    return [200, settlement()];
  });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  const stable = byAttr(root, "data-kasgate-stablecoin");
  const direct = byAttr(root, "data-kasgate-direct");
  assert.ok(stable.hasAttribute("hidden") && !direct.hasAttribute("hidden"));
  assert.equal(railBtn(root, "direct:kas").getAttribute("aria-checked"), "true");
  railBtn(root, "base:usdc").click();
  await sleep(20);
  assert.ok(!stable.hasAttribute("hidden") && direct.hasAttribute("hidden"));
  assert.equal(railBtn(root, "base:usdc").getAttribute("aria-checked"), "true");
  assert.match(byAttr(root, "data-kasgate-beta-caps").textContent, /\$250 per checkout · \$2,500 per merchant per day · \$10,000 global per day/);
  assert.match(byAttr(root, "data-kasgate-merchant-receives").textContent, /exactly \$49\.99 USDC on Base/);
  const refund = byAttr(root, "data-kasgate-refund-input");
  refund.value = TREASURY.replace("kaspatest", "kaspa");
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(10);
  assert.match(byAttr(root, "data-kasgate-refund-error").textContent, /Mainnet/);
  assert.equal(refund.getAttribute("aria-invalid"), "true");
  assert.equal(calls.filter((c) => c.path === "/api/pay/stablecoin/quote").length, 0);
  refund.value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(20);
  const quoteCall = calls.find((c) => c.path === "/api/pay/stablecoin/quote");
  assert.deepEqual(quoteCall.body, { settlement_rail: "base:usdc", merchant_payout_usd: "49.99" });
  assert.equal(quoteCall.credentials, "omit");
  assert.equal(quoteCall.redirect, "error");
  assert.ok(!byAttr(root, "data-kasgate-two-output").hasAttribute("hidden"));
  assert.equal(byAttr(root, "data-kasgate-output1-kas").textContent, "502.41206031 KAS");
  assert.equal(byAttr(root, "data-kasgate-output1-sompi").textContent, "50,241,206,031 sompi");
  assert.equal(byAttr(root, "data-kasgate-output2-kas").textContent, "7.53618091 KAS");
  assert.match(byAttr(root, "data-kasgate-output2-sompi").textContent, /1\.5% of output 1/);
  assert.equal(byAttr(root, "data-kasgate-output2-address").textContent, TREASURY);
  assert.equal(byAttr(root, "data-kasgate-total-kas").textContent, "509.94824122 KAS");
  assert.match(byAttr(root, "data-kasgate-buyer-pays-all").textContent, /Buyer pays all.*ONE Kaspa testnet-10 transaction.*exactly \$49\.99 USDC/);
  byAttr(root, "data-kasgate-stable-lock").click();
  await sleep(20);
  const open = calls.find((c) => c.path === "/api/pay/stablecoin/settlements");
  assert.deepEqual(open.body, { session_id: SID, settlement_rail: "base:usdc", merchant_payout_address: EVM, buyer_refund_address: BUYER });
  assert.equal(byAttr(root, "data-kasgate-output1-address").textContent, DEPOSIT);
  assert.ok(!byAttr(root, "data-kasgate-stable-pay").hasAttribute("hidden"));
  assert.equal(railBtn(root, "tron:usdt"), undefined, "the retired tron:usdt rail is not offered");
  assert.ok(railBtn(root, "direct:kas").hasAttribute("disabled"));
  assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), "waiting");
  const txInput = findAll(root, (n) => n.getAttribute("id") === "kgp-stable-txid")[0];
  txInput.value = TXID;
  byAttr(root, "data-kasgate-stable-submit").click();
  await sleep(20);
  assert.deepEqual(calls.find((c) => c.path.endsWith("/payment")).body, { buyer_kas_txid: TXID });
  const lifecycle = byAttr(root, "data-kasgate-swap-lifecycle");
  assert.equal(lifecycle.getAttribute("data-hold"), "true");
  assert.match(byAttr(root, "data-kasgate-swap-status").textContent, /KYC\/AML/);
  assert.ok(byAttr(root, "data-kasgate-stable-pay").hasAttribute("hidden"));
  await sleep(3200);
  assert.ok(syncs >= 1);
  assert.equal(lifecycle.getAttribute("data-status"), "finished");
  const hashes = findAll(byAttr(root, "data-kasgate-hashes"), (n) => n.hasAttribute("data-hash"));
  assert.deepEqual(hashes.map((n) => n.getAttribute("data-hash")), ["buyer_kas_txid", "swap_order_id", "swap_tx_hash", "merchant_stablecoin_tx_hash"]);
  assert.ok(hashes[1].textContent.includes("Swap provider order ID"));
  assert.ok(hashes[2].textContent.includes("Provider deposit (payin) tx \u00b7 Kaspa"));
  assert.ok(hashes[3].textContent.includes(PAYOUT_HASH));
  const settled = events.find((e) => e.type === "kasgate-pay:stablecoin-settled");
  assert.equal(settled.detail.merchant_stablecoin_tx_hash, PAYOUT_HASH);
  assert.equal(settled.detail.sandbox, undefined);
  api.close();
});

test("auto.js: sandbox (demo session, no merchant session) falls back to a MockSwapProvider-shaped simulation", async () => {
  const { api, body, calls, events } = loadAutoJs((path, reqBody) => {
    if (path === "/api/pay/config") return [200, PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, true)];
    if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, true)];
    if (path === "/api/pay/stablecoin/config") return [200, CONFIG];
    if (path === "/api/pay/stablecoin/quote") return [401, { error: "Not signed in" }];
    return [500, {}];
  }, { "data-demo": "true", "data-usdc-base-address": EVM });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(20);
  assert.equal(byAttr(root, "data-kasgate-swap-mode").textContent, "Sandbox simulation");
  assert.match(byAttr(root, "data-kasgate-stable-msg").textContent, /Sandbox simulation.*MockSwapProvider.*Nothing is charged/);
  assert.equal(byAttr(root, "data-kasgate-output1-kas").textContent, "502.41206031 KAS");
  assert.equal(byAttr(root, "data-kasgate-output2-kas").textContent, "7.53618091 KAS");
  byAttr(root, "data-kasgate-stable-lock").click();
  await sleep(10);
  assert.equal(calls.filter((c) => c.path === "/api/pay/stablecoin/settlements").length, 0);
  const sim = byAttr(root, "data-kasgate-stable-simulate");
  assert.ok(!sim.hasAttribute("hidden"));
  sim.click();
  const seen = [];
  for (let n = 0; n < 60; n++) {
    const lc = byAttr(root, "data-kasgate-swap-lifecycle");
    const v = lc.getAttribute("data-status") + "|" + lc.getAttribute("data-hold");
    if (seen[seen.length - 1] !== v) seen.push(v);
    if (v.startsWith("finished")) break;
    await sleep(100);
  }
  assert.ok(seen.includes("confirming|true"), "sandbox shows the KYC/AML verifying hold: " + seen.join(" > "));
  assert.ok(["exchanging", "sending"].every((s) => seen.some((v) => v.startsWith(s))), seen.join(" > "));
  assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), "finished");
  const done = events.find((e) => e.type === "kasgate-pay:stablecoin-settled");
  assert.equal(done.detail.sandbox, true);
  assert.equal(done.detail.rail, "base:usdc");
  assert.match(done.detail.merchant_stablecoin_tx_hash, /^0x[0-9a-f]{64}$/);
  api.close();
});

test("auto.js: stablecoin rails respect the $250 stablecoin limit and a missing payout address", async () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : path === "/api/pay/stablecoin/config" ? [200, CONFIG] : [404, {}]));
  api.openCheckout({ amount: "250.01", item: "Big" });
  await sleep(20);
  let root = sheetOf(body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  assert.ok(byAttr(root, "data-kasgate-stable-quote").hasAttribute("disabled"));
  assert.match(byAttr(root, "data-kasgate-stable-msg").textContent, /capped at \$250 per checkout/);
  // A Direct KAS order has no Base payout address to fall back to, so USDC on Base has no payout address here.
  api.openCheckout({ amount: "20.00", item: "Small", settlement: "kas:kaspa", address: BUYER });
  await sleep(20);
  root = sheetOf(body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  assert.ok(byAttr(root, "data-kasgate-stable-quote").hasAttribute("disabled"));
  assert.match(byAttr(root, "data-kasgate-stable-msg").textContent, /payout address/);
  api.close();
});


// ---------------------------------------------------------------- QA round 1 (M1, L1, L2, N1-N5)

import { feeRuleText, normalizeStablecoinError, stablecoinErrorMessage } from "./kasgate-pay-stablecoin.ts";
import { buildEmbedSnippet, parseStablecoinEndpoint } from "./kasgate-pay.ts";

const NO_ENDPOINT_MSG = "This merchant hasn't connected stablecoin settlement. Pay with Direct KAS.";
const liveResponder = (path, reqBody) => {
  if (path === "/api/pay/config") return [200, PAY_CONFIG];
  if (path === "/api/pay/sessions") return [201, paySession(reqBody, false)];
  if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, false)];
  if (path === "/api/pay/stablecoin/config") return [200, CONFIG];
  if (path === "/api/pay/stablecoin/quote") return [200, QUOTE];
  return [404, {}];
};

test("M1: cross-origin embed without data-stablecoin-endpoint disables USDC/USDT, shows the message and sends no stablecoin request", async () => {
  const { api, body, calls } = loadAutoJs(liveResponder, { "data-stablecoin-endpoint": null, "data-usdc-base-address": EVM });
  assert.equal(api.stablecoinConnected(), false);
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  assert.ok(railBtn(root, "base:usdc").hasAttribute("disabled"));
  assert.equal(railBtn(root, "tron:usdt"), undefined, "the retired tron:usdt rail is not offered");
  assert.ok(!railBtn(root, "direct:kas").hasAttribute("disabled"));
  assert.equal(byAttr(root, "data-kasgate-rail-note").textContent, NO_ENDPOINT_MSG);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  assert.equal(railBtn(root, "base:usdc").getAttribute("aria-checked"), "false");
  assert.ok(byAttr(root, "data-kasgate-direct") && !byAttr(root, "data-kasgate-direct").hasAttribute("hidden"));
  assert.equal(calls.filter((c) => c.path.startsWith("/api/pay/stablecoin")).length, 0);
  api.close();
});

test("M1: an endpoint is connected when data-stablecoin-endpoint is set, when the default endpoint is same-origin, and in sandbox mode", async () => {
  // explicit endpoint on a merchant site
  let h = loadAutoJs(liveResponder, { "data-usdc-base-address": EVM });
  assert.equal(h.api.stablecoinConnected(), true);
  h.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  let root = sheetOf(h.body);
  assert.ok(!railBtn(root, "base:usdc").hasAttribute("disabled"));
  assert.equal(byAttr(root, "data-kasgate-rail-note").textContent, "");
  railBtn(root, "base:usdc").click();
  await sleep(30);
  assert.equal(railBtn(root, "base:usdc").getAttribute("aria-checked"), "true");
  assert.ok(h.calls.some((c) => c.path === "/api/pay/stablecoin/config"));
  h.api.close();
  // same-origin default endpoint (the KasGate site itself): data-api-base === page origin, no explicit attribute
  h = loadAutoJs(liveResponder, { "data-stablecoin-endpoint": null, "data-usdc-base-address": EVM }, "https://kasgate.test");
  assert.equal(h.api.stablecoinConnected(), true);
  h.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  root = sheetOf(h.body);
  assert.ok(!railBtn(root, "base:usdc").hasAttribute("disabled"));
  h.api.close();
  // sandbox (data-demo) on a merchant site without an endpoint: allowed (local simulation), and still no cross-origin calls
  h = loadAutoJs((path, reqBody) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : path === "/api/pay/sessions" ? [201, paySession(reqBody, true)] : path.startsWith("/api/pay/sessions/") ? [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, true)] : [404, {}]),
    { "data-stablecoin-endpoint": null, "data-demo": "true", "data-usdc-base-address": EVM });
  h.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  root = sheetOf(h.body);
  assert.ok(!railBtn(root, "base:usdc").hasAttribute("disabled"));
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(30);
  assert.equal(byAttr(root, "data-kasgate-swap-mode").textContent, "Sandbox simulation");
  assert.equal(h.calls.filter((c) => c.path.startsWith("/api/pay/stablecoin")).length, 0);
  h.api.close();
});

test("L2: auto.js and the library read both error shapes and never show a raw machine code", () => {
  const { api } = loadAutoJs(() => [404, {}]);
  const proxy = { error: "above the $250 stablecoin per-checkout limit", code: "swap_cap_exceeded" };
  const gateway = { error: "swap_cap_exceeded", message: "above the $250 stablecoin per-checkout limit" };
  for (const body of [proxy, gateway]) {
    assert.match(api.stablecoinErrorText(body), /exceed a stablecoin limit/);
    assert.match(stablecoinErrorMessage(body, 422), /exceed a stablecoin limit/);
    assert.equal(normalizeStablecoinError(body).code, "swap_cap_exceeded");
  }
  // unknown code: the human message wins; with no message there is a generic line, never the code
  assert.equal(api.stablecoinErrorText({ error: "brand_new_code", message: "Something readable" }), "Something readable");
  assert.equal(api.stablecoinErrorText({ error: "Something readable", code: "brand_new_code" }), "Something readable");
  assert.equal(stablecoinErrorMessage({ error: "brand_new_code" }, 500), "Request failed (500).");
  assert.ok(!/brand_new_code/.test(api.stablecoinErrorText({ error: "brand_new_code" })));
  assert.equal(stablecoinErrorMessage({ detail: [{ msg: "x" }] }, 422), "Request failed (422).");
  assert.equal(stablecoinErrorMessage(null, 502), "Request failed (502).");
  api.close();
});

test("L2: a gateway-shaped 401/404 from the merchant proxy still falls back to the sandbox only for sandbox orders", async () => {
  const { api, body, calls } = loadAutoJs((path, reqBody) => {
    if (path === "/api/pay/config") return [200, PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, false)];
    if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, false)];
    if (path === "/api/pay/stablecoin/config") return [200, CONFIG];
    if (path === "/api/pay/stablecoin/quote") return [422, { error: "swap_cap_exceeded", message: "above the $250 stablecoin per-checkout limit" }];
    return [404, {}];
  }, { "data-usdc-base-address": EVM });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(30);
  const msg = byAttr(root, "data-kasgate-stable-msg").textContent;
  assert.match(msg, /exceed a stablecoin limit/);
  assert.ok(!/swap_cap_exceeded/.test(msg));
  assert.ok(calls.some((c) => c.path === "/api/pay/stablecoin/quote"));
  api.close();
});

test("N1: fee copy follows platform_fee_bps / platform_fee_min_sompi, with defaults before /config loads", async () => {
  assert.equal(feeRuleText(), "0% under 26.67 KAS, 0.75% from 26.67 KAS");
  assert.equal(feeRuleText(100, 50_000_000n), "0% under 50.00 KAS, 1% from 50.00 KAS");
  assert.equal(feeRuleText(125, 20_000_000n), "0% under 16.00 KAS, 1.25% from 16.00 KAS");
  assert.equal(feeRuleText(105, 100_000_000n), "0% under 95.24 KAS, 1.05% from 95.24 KAS");
  const cfg = { ...CONFIG, platform_fee_bps: 100, platform_fee_min_sompi: 50000000 };
  const { api, body } = loadAutoJs((path, reqBody) => (path === "/api/pay/stablecoin/config" ? [200, cfg] : liveResponder(path, reqBody)), { "data-usdc-base-address": EVM });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  assert.match(byAttr(root, "data-kasgate-output2-title").textContent, /KasGate protocol fee \(0\.75%; 0% while under the 0\.2 KAS minimum\)/);
  railBtn(root, "base:usdc").click();
  await sleep(40);
  assert.match(byAttr(root, "data-kasgate-output2-title").textContent, /KasGate protocol fee \(1%; 0% while under the 0\.5 KAS minimum\)/);
  api.close();
});

test("N2: Base payout addresses are checked with EIP-55 (mixed case must match Keccak-256); lower/upper case stay valid", () => {
  const { api } = loadAutoJs(() => [404, {}]);
  const good = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"; // EIP-55 reference vector
  assert.equal(api.checkStablecoinPayout("base:usdc", good), true);
  assert.equal(api.checkStablecoinPayout("base:usdc", good.toLowerCase()), true);
  assert.equal(api.checkStablecoinPayout("base:usdc", "0x" + good.slice(2).toUpperCase()), true);
  assert.equal(api.checkStablecoinPayout("base:usdc", good.replace("aAeb", "AAeb")), false); // one flipped case
  assert.equal(api.checkStablecoinPayout("base:usdc", EVM), true);
  assert.equal(api.checkStablecoinPayout("base:usdc", "0x" + "0".repeat(40)), false);
  assert.equal(api.checkStablecoinPayout("base:usdc", "0x123"), false);
  // parity with the library's validator (kasgate-pay.ts isEvmAddress) on a flip of every letter
  for (let i = 2; i < good.length; i += 1) {
    const ch = good[i];
    if (!/[a-fA-F]/.test(ch)) continue;
    const flipped = good.slice(0, i) + (ch === ch.toUpperCase() ? ch.toLowerCase() : ch.toUpperCase()) + good.slice(i + 1);
    assert.equal(api.checkStablecoinPayout("base:usdc", flipped), validatePayoutAddress("base:usdc", flipped).ok, flipped);
  }
  api.close();
});

test("N3: a quote or settlement whose merchant_payout_usd differs from the checkout price is rejected", () => {
  const { api } = loadAutoJs(() => [404, {}]);
  assert.ok(api.checkStablecoinQuote(QUOTE, "base:usdc", "49.99"));
  assert.ok(api.checkStablecoinQuote({ ...QUOTE, merchant_payout_usd: "49.99" }, "base:usdc", "49.990000"));
  assert.equal(api.checkStablecoinQuote({ ...QUOTE, merchant_payout_usd: "5.000000" }, "base:usdc", "49.99"), null);
  assert.equal(api.checkStablecoinQuote({ ...QUOTE, merchant_payout_usd: "49.990001" }, "base:usdc", "49.99"), null);
  assert.equal(api.checkStablecoinQuote({ ...QUOTE, merchant_payout_usd: undefined }, "base:usdc", "49.99"), null);
  assert.equal(api.checkStablecoinQuote({ ...QUOTE, merchant_payout_usd: "abc" }, "base:usdc", "49.99"), null);
  assert.ok(api.checkStablecoinSettlement(settlement(), { sessionId: SID, rail: "base:usdc", usd: "49.99" }));
  assert.equal(api.checkStablecoinSettlement(settlement({ merchant_payout_usd: "1.000000" }), { sessionId: SID, rail: "base:usdc", usd: "49.99" }), null);
  api.close();
});

test("N5: the remaining gateway codes have copy, and none leaks as a raw code", () => {
  for (const code of ["invalid_amount", "payment_not_found", "swap_error", "invalid_payment", "invalid_fee_split", "invalid_payout", "invalid_payment_header", "rpc_unavailable", "service_unavailable"]) {
    const text = stablecoinErrorText(code, "fallback");
    assert.notEqual(text, "fallback", code);
    assert.ok(!text.includes(code), code);
  }
  // auto.js carries the same copy as the library for every library code
  const { api } = loadAutoJs(() => [404, {}]);
  for (const code of Object.keys(STABLECOIN_ERROR_TEXT)) assert.equal(api.stablecoinErrorText({ error: code, message: "m" }), STABLECOIN_ERROR_TEXT[code], code);
  api.close();
});

test("M1 docs/snippet: data-stablecoin-endpoint is validated and emitted by the snippet generator", () => {
  assert.equal(parseStablecoinEndpoint("https://shop.example/kasgate/stablecoin/"), "https://shop.example/kasgate/stablecoin");
  assert.equal(parseStablecoinEndpoint("http://localhost:3000/sc"), "http://localhost:3000/sc");
  for (const bad of ["http://shop.example/x", "javascript:alert(1)", "https://u:p@shop.example/x", "https://shop.example/x?a=1", "ftp://x", "nope", ""]) assert.equal(parseStablecoinEndpoint(bad), null, bad);
  const base = { merchant: "S", settlement: "usdc:base", address: getRail("usdc:base").sampleAddress };
  assert.ok(!buildEmbedSnippet(base).includes("data-stablecoin-endpoint"));
  assert.ok(buildEmbedSnippet({ ...base, stablecoinEndpoint: "https://shop.example/sc" }).includes('data-stablecoin-endpoint="https://shop.example/sc" async>'));
  assert.ok(!buildEmbedSnippet({ ...base, stablecoinEndpoint: "javascript:alert(1)" }).includes("data-stablecoin-endpoint"));
});

// ---------------------------------------------------------------- fee schedule v2

test("fee schedule v2: Pay 0.75 % default, 0 bps launch tier has no fee and no Output 2", () => {
  assert.equal(protocolFeeSompi(10_000_000_000n), 75_000_000n);
  assert.equal(protocolFeeSompi(1_000_000_000n), 0n);
  assert.equal(protocolFeeSompi(10_000_000_000n, 0), 0n);
  assert.equal(platformFeeSompi(10_000_000_000n), 75_000_000n);
  assert.equal(platformFeeSompi(10_000_000_000n, 0n), 0n);
  assert.equal(feeRuleText(), "0% under 26.67 KAS, 0.75% from 26.67 KAS");
  assert.equal(platformFeeSompi(1_000_000_000n), 0n);
  assert.equal(platformFeeSompi(2_666_666_533n), 0n);
  assert.equal(platformFeeSompi(2_667_000_000n), 20_002_500n);
  assert.equal(feeRuleText(0), "0% (launch tier, no fee output)");
  const zero = twoOutputBreakdown(X, 0n, X, 0);
  assert.ok(zero && zero.consistent && zero.protocolFeeSompi === 0n);
  assert.equal(swapSpreadSompi(10_000_000_000n, 50), 50_000_000n);
  assert.equal(SWAP_SPREAD_BUFFER_BPS, 200);
  assert.equal(closableFromLabel(41_000_000n), "closable from 0.41 KAS");
});

test("fee schedule v2: a zero-fee settlement has exactly one output (library and auto.js agree)", () => {
  const single = settlement({
    protocol_fee_sompi: 0, total_buyer_sompi: Number(X),
    outputs: [{ role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) }],
  });
  assert.ok(parseStablecoinSettlement(single));
  // A zero fee with a stray second output, or a positive fee with one output, is refused.
  assert.equal(parseStablecoinSettlement(settlement({ protocol_fee_sompi: 0, total_buyer_sompi: Number(X) })), null);
  assert.equal(parseStablecoinSettlement(settlement({ outputs: [settlement().outputs[0]] })), null);
  const { api } = loadAutoJs(() => [404, {}]);
  assert.ok(api.checkStablecoinSettlement(single, { sessionId: SID, rail: "base:usdc" }));
  assert.equal(api.checkStablecoinSettlement(settlement({ protocol_fee_sompi: 0, total_buyer_sompi: Number(X) }), {}), null);
  assert.equal(api.checkStablecoinSettlement(settlement({ outputs: [settlement().outputs[0]] }), {}), null);
  assert.equal(api.stablecoinFeeSompi(String(X), 0), "0");
  assert.equal(api.stablecoinFeeSompi("10000000000", 75), "75000000");
  api.close();
});

test("auto.js: 1-output USDC checkout renders scannable QR, wallet link, collapsed txid fallback, and auto-detects via /sync", async () => {
  let syncCalls = 0;
  const zeroCfg = { ...CONFIG, platform_fee_bps: 0 };
  const zeroQuote = { ...QUOTE, protocol_fee_sompi: 0, total_buyer_sompi: Number(X) };
  const oneOut = (over = {}) => settlement({
    protocol_fee_sompi: 0,
    total_buyer_sompi: Number(X),
    outputs: [{ role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) }],
    ...over,
  });
  const { api, body, events } = loadAutoJs((path, reqBody, method) => {
    if (path === "/api/pay/config") return [200, PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, false)];
    if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, false)];
    if (path === "/api/pay/stablecoin/config") return [200, zeroCfg];
    if (path === "/api/pay/stablecoin/quote") return [200, zeroQuote];
    if (path === "/api/pay/stablecoin/settlements" && method === "POST") return [201, oneOut({ buyer_refund_address: reqBody.buyer_refund_address })];
    if (path.endsWith("/sync")) {
      syncCalls++;
      return [200, oneOut({ buyer_kas_txid: TXID, swap_tx_hash: TXID, merchant_stablecoin_tx_hash: PAYOUT_HASH, status: "finished", provider_status: "finished", settled_at: new Date().toISOString() })];
    }
    return [200, oneOut()];
  });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(20);
  // Before locking, no deposit address exists yet so QR card stays hidden.
  assert.ok(byAttr(root, "data-kasgate-stable-qr-card").hasAttribute("hidden"));
  byAttr(root, "data-kasgate-stable-lock").click();
  await sleep(20);
  assert.equal(byAttr(root, "data-kasgate-breakdown-title").textContent, "One transaction, one output");
  assert.ok(!byAttr(root, "data-kasgate-stable-qr-card").hasAttribute("hidden"));
  const openLink = byAttr(root, "data-kasgate-stable-open-wallet");
  assert.ok(openLink.getAttribute("href").startsWith(DEPOSIT.toLowerCase() + "?amount="));
  assert.match(byAttr(root, "data-kasgate-stable-qr-help").textContent, /Kaspium.*Tangem, Ledger/);
  const fallback = byAttr(root, "data-kasgate-stable-txid-fallback");
  assert.ok(!fallback.hasAttribute("open"), "txid paste fallback starts collapsed");
  // Without ever pasting a txid, automatic polling calls /sync and settles the checkout.
  await sleep(3200);
  assert.ok(syncCalls >= 1);
  assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), "finished");
  assert.ok(byAttr(root, "data-kasgate-stable-qr-card").hasAttribute("hidden"));
  assert.ok(events.some((e) => e.type === "kasgate-pay:stablecoin-settled"));
  api.close();
});

// ---------------------------------------------------------------- plain-address Kaspa payment QR codes

import { encodeQr as kgEncodeQr, qrSvgPath as kgQrSvgPath } from "./qr.ts";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

const plainPath = (text) => kgQrSvgPath(kgEncodeQr(text), 4);
function qrPathOf(box) {
  const paths = findAll(box, (n) => n.tagName === "PATH");
  assert.equal(paths.length, 1, "QR box holds exactly one SVG path");
  return paths[0].getAttribute("d") ?? "";
}
const CLARITY = /Use Amount QR for Kaspa native wallets like Kaspium, or Plain address QR for Tangem, Ledger, and other wallets\./;

test("auto.js: Direct KAS Pay QR defaults to Amount QR and toggles cleanly to Plain address QR", async () => {
  const { api, body } = loadAutoJs(liveResponder, { "data-stablecoin-endpoint": null, "data-usdc-base-address": EVM });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  railBtn(root, "direct:kas").click();
  await sleep(30);
  const card = byAttr(root, "data-kasgate-wallets");
  assert.ok(card && !card.hasAttribute("hidden"), "wallet card visible for a live pending Direct KAS session");
  const dAmount = qrPathOf(byAttr(root, "data-kasgate-qr"));
  assert.equal(dAmount, plainPath(DEPOSIT.toLowerCase() + "?amount=499.9"), "Direct KAS QR defaults to Amount QR");
  assert.match(byAttr(root, "data-kasgate-qr-clarity").textContent, CLARITY);
  // Switch to Plain address QR for Tangem, Ledger, and other wallets.
  findAll(root, (n) => n.getAttribute("data-kasgate-qr-mode") === "plain")[0].click();
  const dPlain = qrPathOf(byAttr(root, "data-kasgate-qr"));
  assert.equal(dPlain, plainPath(DEPOSIT.toLowerCase()), "Plain address QR payload is the plain lowercase deposit address");
  // Deep link keeps the amount so wallets that open kaspa: links directly pre-fill it.
  assert.equal(byAttr(root, "data-kasgate-open-wallet").getAttribute("href"), DEPOSIT.toLowerCase() + "?amount=499.9");
  const rows = byAttr(root, "data-kasgate-direct-pay-rows");
  assert.equal(byAttr(rows, "data-kasgate-direct-kas").textContent, "499.9 KAS");
  const labels = findAll(rows, (n) => n.tagName === "BUTTON").map((b) => b.getAttribute("aria-label"));
  assert.deepEqual(labels, ["Copy exact KAS amount", "Copy TN10 deposit address"]);
  const exchange = byAttr(root, "data-kasgate-exchange-pay");
  assert.ok(exchange);
  assert.ok(byAttr(exchange, "data-kasgate-direct-pay-rows"));
  assert.ok(exchange.textContent.includes(EXCHANGE_PAY_COPY.label));
  const exchangeSteps = byAttr(exchange, "data-kasgate-exchange-steps");
  assert.equal(exchangeSteps.tagName, "OL");
  assert.deepEqual(findAll(exchangeSteps, (n) => n.tagName === "LI").map((n) => n.textContent), [...EXCHANGE_PAY_COPY.steps]);
  api.close();
});

test("auto.js: 1-output USDC checkout QR defaults to Amount QR and toggles cleanly to Plain address QR", async () => {
  const zeroCfg = { ...CONFIG, platform_fee_bps: 0 };
  const zeroQuote = { ...QUOTE, protocol_fee_sompi: 0, total_buyer_sompi: Number(X) };
  const oneOut = (over = {}) => settlement({
    protocol_fee_sompi: 0,
    total_buyer_sompi: Number(X),
    outputs: [{ role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) }],
    ...over,
  });
  const { api, body } = loadAutoJs((path, reqBody, method) => {
    if (path === "/api/pay/config") return [200, PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, false)];
    if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, false)];
    if (path === "/api/pay/stablecoin/config") return [200, zeroCfg];
    if (path === "/api/pay/stablecoin/quote") return [200, zeroQuote];
    if (path === "/api/pay/stablecoin/settlements" && method === "POST") return [201, oneOut({ buyer_refund_address: reqBody.buyer_refund_address })];
    return [200, oneOut()];
  });
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(20);
  byAttr(root, "data-kasgate-stable-lock").click();
  await sleep(20);
  assert.ok(!byAttr(root, "data-kasgate-stable-qr-card").hasAttribute("hidden"));
  const dAmount = qrPathOf(byAttr(root, "data-kasgate-stable-qr"));
  assert.equal(dAmount, plainPath(DEPOSIT.toLowerCase() + "?amount=502.41206031"), "1-output USDC QR defaults to Amount QR");
  findAll(root, (n) => n.getAttribute("data-kasgate-stable-qr-mode") === "plain")[0].click();
  const dPlain = qrPathOf(byAttr(root, "data-kasgate-stable-qr"));
  assert.equal(dPlain, plainPath(DEPOSIT.toLowerCase()), "Plain address QR payload is the plain lowercase swap deposit address");
  assert.match(byAttr(root, "data-kasgate-stable-qr-help").textContent, CLARITY);
  assert.equal(byAttr(root, "data-kasgate-stable-open-wallet").getAttribute("href"), DEPOSIT.toLowerCase() + "?amount=502.41206031");
  assert.equal(byAttr(root, "data-kasgate-output1-kas").textContent, "502.41206031 KAS");
  const labels = findAll(root, (n) => n.tagName === "BUTTON").map((b) => b.getAttribute("aria-label"));
  assert.ok(labels.includes("Copy exact KAS amount"));
  assert.ok(labels.includes("Copy swap deposit address"));
  api.close();
});

test("apps/web: Kaspa checkout QR toggle supports Amount QR and Plain address QR with strict single-output guards", () => {
  const src = readFileSync(new URL("./kasgate-pay-auto-js.ts", import.meta.url), "utf8");
  assert.ok(src.includes('drawQr(qrMode === "amount" ? st.payUri : st.plainAddr)'));
  assert.ok(src.includes('drawQrInto(scQrBox, scQrMode === "amount" ? scQrUri : scQrPlain)'));
  assert.match(src, /atomic_two_output_single_qr_refused/);
  const roots = ["app", "components", "lib"].map((d) => new URL("../" + d + "/", import.meta.url).pathname);
  const qrUsers = [];
  const walk = (dir) => {
    for (const e of readdirSync(dir, { withFileTypes: true })) {
      const p = join(dir, e.name);
      if (e.isDirectory()) walk(p);
      else if (/\.(tsx?|mjs)$/.test(e.name) && !/\.test\.mjs$/.test(e.name) && /<QrCode\b/.test(readFileSync(p, "utf8"))) qrUsers.push(p.replace(/^.*\/apps\/web\//, ""));
    }
  };
  for (const r of roots) walk(r);
  assert.deepEqual(qrUsers.sort(), ["components/checkout-preview-modal.tsx", "components/pay-any-invoice.tsx", "components/pay-ops-panel.tsx", "components/pay-v2-checkout.tsx", "components/pos-counter.tsx"]);
});

// ---------------------------------------------------------------- instant "Payment received on Kaspa" (1-output USDC checkout)

const KAS_RECEIVED_TITLE = "Payment received on Kaspa";
const KAS_RECEIVED_SUB = "Your KAS payment is confirmed on-chain. USDC is settling to the merchant in the background (~2\u20133 min) \u2014 you can safely close this window.";
const L1_TXID = "7c1e9a4b2d6f8e0a3c5b7d9f1e3a5c7b9d1f3e5a7c9b1d3f5e7a9c1b3d5f7e9a";

/** Drives a live 1-output USDC checkout up to the open settlement; /sync answers come from `syncState`. */
async function openOneOutputUsdc(syncState, fee = 0) {
  const feeN = Number(fee);
  const cfg = { ...CONFIG, platform_fee_bps: feeN ? 150 : 0 };
  const quote = { ...QUOTE, protocol_fee_sompi: feeN, total_buyer_sompi: Number(X) + feeN };
  const settle = (over = {}) => settlement({
    protocol_fee_sompi: feeN,
    total_buyer_sompi: Number(X) + feeN,
    outputs: feeN
      ? [{ role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) }, { role: "protocol_fee", address: TREASURY, amount_sompi: feeN }]
      : [{ role: "swap_deposit", address: DEPOSIT, amount_sompi: Number(X) }],
    ...over,
  });
  const state = { syncs: 0, current: {} };
  const loaded = loadAutoJs((path, reqBody, method) => {
    if (path === "/api/pay/config") return [200, PAY_CONFIG];
    if (path === "/api/pay/sessions") return [201, paySession(reqBody, false)];
    if (path.startsWith("/api/pay/sessions/")) return [200, paySession({ merchant_id: "demo-store", item_name: "Hoodie", amount_usd: "49.99" }, false)];
    if (path === "/api/pay/stablecoin/config") return [200, cfg];
    if (path === "/api/pay/stablecoin/quote") return [200, quote];
    if (path === "/api/pay/stablecoin/settlements" && method === "POST") return [201, settle({ buyer_refund_address: reqBody.buyer_refund_address })];
    if (path.endsWith("/sync")) {
      state.syncs++;
      return [200, settle(syncState(state.syncs, state))];
    }
    return [200, settle()];
  });
  loaded.api.openCheckout({ amount: "49.99", item: "Hoodie" });
  await sleep(30);
  const root = sheetOf(loaded.body);
  railBtn(root, "base:usdc").click();
  await sleep(20);
  byAttr(root, "data-kasgate-refund-input").value = BUYER;
  byAttr(root, "data-kasgate-stable-quote").click();
  await sleep(20);
  byAttr(root, "data-kasgate-stable-lock").click();
  await sleep(20);
  return { ...loaded, root, state };
}
const isHidden = (n) => !!n && n.hasAttribute("hidden");

for (const [label, over] of [
  ["buyer_kas_txid bound while waiting", { buyer_kas_txid: L1_TXID, status: "waiting", provider_status: "waiting" }],
  ["confirming", { buyer_kas_txid: L1_TXID, status: "confirming", provider_status: "confirming" }],
  ["exchanging", { buyer_kas_txid: L1_TXID, status: "exchanging", provider_status: "exchanging" }],
  ["sending", { buyer_kas_txid: L1_TXID, status: "sending", provider_status: "sending" }],
  ["exchanging before the txid is echoed", { buyer_kas_txid: null, status: "exchanging", provider_status: "exchanging" }],
]) {
  test(`auto.js: 1-output USDC shows "Payment received on Kaspa" and hides the payment request on ${label}`, async () => {
    const { api, body: loadedBody, root, events, state } = await openOneOutputUsdc(() => over);
    // Before payment: the payment request is visible and the confirmed view is hidden.
    assert.ok(!isHidden(byAttr(root, "data-kasgate-two-output")));
    assert.ok(!isHidden(byAttr(root, "data-kasgate-stable-qr-card")));
    assert.ok(!isHidden(byAttr(root, "data-kasgate-stable-pay")));
    assert.ok(isHidden(byAttr(root, "data-kasgate-kaspa-received")));
    await sleep(3200);
    const view = byAttr(root, "data-kasgate-kaspa-received");
    assert.ok(!isHidden(view), "confirmed-on-Kaspa view is shown");
    assert.equal(view.getAttribute("data-state"), "received");
    assert.equal(byAttr(root, "data-kasgate-kaspa-received-title").textContent, KAS_RECEIVED_TITLE);
    assert.equal(byAttr(root, "data-kasgate-kaspa-received-sub").textContent, KAS_RECEIVED_SUB);
    // QR, countdown, deposit request and "Already paid? Paste txid" fallback are all hidden.
    assert.ok(isHidden(byAttr(root, "data-kasgate-two-output")), "breakdown (QR, deposit address, countdown) hidden");
    assert.ok(isHidden(byAttr(root, "data-kasgate-stable-qr-card")), "QR hidden");
    assert.ok(isHidden(byAttr(root, "data-kasgate-stable-pay")), "txid fallback card hidden");
    assert.ok(isHidden(byAttr(root, "data-kasgate-stable-txid-fallback").parentNode), "paste txid fallback hidden");
    assert.ok(isHidden(byAttr(root, "data-kasgate-stable-countdown").parentNode.parentNode), "countdown hidden");
    assert.ok(isHidden(byAttr(root, "data-kasgate-stable-setup")), "refund / quote card hidden");
    assert.ok(isHidden(byAttr(root, "data-kasgate-swap-lifecycle")), "swap status card replaced by the indicator");
    const link = byAttr(root, "data-kasgate-kaspa-tx-link");
    if (over.buyer_kas_txid) {
      assert.ok(!isHidden(byAttr(root, "data-kasgate-kaspa-tx-row")));
      assert.equal(link.getAttribute("href"), "https://tn10.kaspa.stream/txs/" + L1_TXID);
      assert.equal(link.getAttribute("target"), "_blank");
      assert.equal(link.getAttribute("rel"), "noopener noreferrer");
      assert.equal(byAttr(root, "data-kasgate-kaspa-tx").textContent, L1_TXID);
    } else {
      assert.ok(isHidden(byAttr(root, "data-kasgate-kaspa-tx-row")), "no explorer link without a txid");
    }
    assert.ok(isHidden(byAttr(root, "data-kasgate-base-tx-row")), "no Base payout link before settlement");
    const step = byAttr(root, "data-kasgate-settlement-step").textContent;
    const want = over.status === "exchanging" ? "Converting to USDC" : over.status === "sending" ? "Sending USDC to merchant" : "Confirming on Kaspa";
    assert.equal(step, "Background settlement: " + want);
    // Not settled yet: no merchant settled event fires on Kaspa receipt.
    assert.ok(!events.some((e) => e.type === "kasgate-pay:stablecoin-settled"));
    // Background polling continues while the swap is in progress.
    const before = state.syncs;
    await sleep(3200);
    assert.ok(state.syncs > before, "polling continues in the confirmed-on-Kaspa state");
    assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), over.status, "backend status is shown truthfully");
    // Close works and does not fake a settled callback.
    byAttr(root, "data-kasgate-kaspa-received-close").click();
    assert.equal(sheetOf(loadedBody), undefined);
    assert.ok(!events.some((e) => e.type === "kasgate-pay:stablecoin-settled"));
    api.close();
  });
}

test("auto.js: 1-output USDC transitions live from Payment received on Kaspa to USDC settled with the Base explorer link", async () => {
  const { api, root, events, state } = await openOneOutputUsdc((n) =>
    n <= 1
      ? { buyer_kas_txid: L1_TXID, status: "exchanging", provider_status: "exchanging" }
      : n === 2
        ? { buyer_kas_txid: L1_TXID, status: "sending", provider_status: "sending" }
        : { buyer_kas_txid: L1_TXID, swap_tx_hash: L1_TXID, merchant_stablecoin_tx_hash: PAYOUT_HASH, status: "finished", provider_status: "finished", settled_at: new Date().toISOString() },
  );
  await sleep(3200);
  const view = byAttr(root, "data-kasgate-kaspa-received");
  assert.ok(!isHidden(view));
  assert.equal(byAttr(root, "data-kasgate-kaspa-received-title").textContent, KAS_RECEIVED_TITLE);
  assert.equal(byAttr(root, "data-kasgate-settlement-step").textContent, "Background settlement: Converting to USDC");
  assert.ok(!events.some((e) => e.type === "kasgate-pay:stablecoin-settled"));
  await sleep(3100);
  assert.equal(byAttr(root, "data-kasgate-kaspa-received-title").textContent, KAS_RECEIVED_TITLE);
  assert.equal(byAttr(root, "data-kasgate-settlement-step").textContent, "Background settlement: Sending USDC to merchant");
  assert.ok(isHidden(byAttr(root, "data-kasgate-two-output")));
  await sleep(3100);
  assert.ok(state.syncs >= 3);
  assert.equal(view.getAttribute("data-state"), "settled");
  assert.equal(byAttr(root, "data-kasgate-kaspa-received-title").textContent, "USDC settled");
  assert.equal(byAttr(root, "data-kasgate-settlement-step").textContent, "USDC settled on Base");
  const base = byAttr(root, "data-kasgate-base-tx-link");
  assert.ok(!isHidden(byAttr(root, "data-kasgate-base-tx-row")));
  assert.equal(base.getAttribute("href"), "https://sepolia.basescan.org/tx/" + PAYOUT_HASH);
  assert.equal(base.getAttribute("rel"), "noopener noreferrer");
  assert.equal(byAttr(root, "data-kasgate-kaspa-tx-link").getAttribute("href"), "https://tn10.kaspa.stream/txs/" + L1_TXID);
  assert.ok(isHidden(byAttr(root, "data-kasgate-two-output")) && isHidden(byAttr(root, "data-kasgate-stable-pay")));
  assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), "finished");
  const settled = events.filter((e) => e.type === "kasgate-pay:stablecoin-settled");
  assert.equal(settled.length, 1, "settled event fires once, only on finished");
  assert.equal(settled[0].detail.merchant_stablecoin_tx_hash, PAYOUT_HASH);
  const after = state.syncs;
  await sleep(3200);
  assert.equal(state.syncs, after, "polling stops once finished");
  api.close();
});

for (const end of ["failed", "refunded"]) {
  test(`auto.js: 1-output USDC leaves the happy confirmed state when the background swap ends ${end}`, async () => {
    const { api, root, events } = await openOneOutputUsdc((n) =>
      n <= 1
        ? { buyer_kas_txid: L1_TXID, status: "sending", provider_status: "sending" }
        : { buyer_kas_txid: L1_TXID, status: end, provider_status: end, error_message: "swap did not complete" },
    );
    await sleep(3200);
    assert.equal(byAttr(root, "data-kasgate-kaspa-received-title").textContent, KAS_RECEIVED_TITLE);
    await sleep(3100);
    const view = byAttr(root, "data-kasgate-kaspa-received");
    assert.ok(!isHidden(view));
    assert.equal(view.getAttribute("data-state"), "closed");
    assert.notEqual(byAttr(root, "data-kasgate-kaspa-received-title").textContent, KAS_RECEIVED_TITLE);
    assert.match(byAttr(root, "data-kasgate-kaspa-received-title").textContent, end === "failed" ? /Settlement failed/ : /refunded/i);
    assert.doesNotMatch(byAttr(root, "data-kasgate-kaspa-received-sub").textContent, /safely close/);
    assert.ok(isHidden(byAttr(root, "data-kasgate-two-output")) && isHidden(byAttr(root, "data-kasgate-stable-pay")), "no payment request after a failed swap");
    assert.ok(isHidden(byAttr(root, "data-kasgate-base-tx-row")));
    assert.ok(!events.some((e) => e.type === "kasgate-pay:stablecoin-settled"));
    api.close();
  });
}

test("auto.js: 2-output USDC checkout keeps the existing swap status view (instant Kaspa view is 1-output only)", async () => {
  const { api, root } = await openOneOutputUsdc(() => ({ buyer_kas_txid: L1_TXID, status: "exchanging", provider_status: "exchanging" }), F);
  await sleep(3200);
  assert.ok(isHidden(byAttr(root, "data-kasgate-kaspa-received")));
  assert.ok(!isHidden(byAttr(root, "data-kasgate-swap-lifecycle")));
  assert.equal(byAttr(root, "data-kasgate-swap-lifecycle").getAttribute("data-status"), "exchanging");
  api.close();
});

// ---------------------------------------------------------------- official KasGate mark in KasGate Pay
import { readFileSync as readMarkFile } from "node:fs";

const OFFICIAL_MARK_SOURCE = readMarkFile(new URL("../components/kasgate-mark.tsx", import.meta.url), "utf8");

/** Every points="..." value of the official <KasGateMark /> component, in document order. */
function officialMarkPoints() {
  return [...OFFICIAL_MARK_SOURCE.matchAll(/<polygon points="([^"]+)"/g)].map((m) => m[1]);
}

function assertOfficialKasGateMark(svg) {
  assert.ok(svg, "KasGate mark is rendered");
  assert.equal(svg.tagName, "SVG");
  assert.equal(svg.ns, "http://www.w3.org/2000/svg");
  assert.equal(svg.getAttribute("viewBox"), "120 70 162 252");
  assert.equal(svg.getAttribute("aria-hidden"), "true");
  const polygons = findAll(svg, (n) => n.tagName === "POLYGON").map((n) => n.getAttribute("points"));
  const official = officialMarkPoints();
  assert.equal(official.length, 14, "official mark has 2 brackets + 12 cube faces");
  assert.deepEqual(polygons, official, "exact official KasGate mark geometry");
  const lines = findAll(svg, (n) => n.tagName === "LINE");
  assert.equal(lines.length, 4, "four links between the cubes");
  assert.ok(!findAll(svg, (n) => n.hasAttribute("data-kaspa-coin-mark")).length);
}

const kasgateMarks = (root) => findAll(root, (n) => n.tagName === "SVG" && n.hasAttribute("data-kasgate-mark"));
const kaspaCoins = (root) => findAll(root, (n) => n.tagName === "SVG" && n.hasAttribute("data-kaspa-coin-mark"));

test("auto.js: official KasGate mark matches components/kasgate-mark.tsx and is built without innerHTML", () => {
  assert.match(OFFICIAL_MARK_SOURCE, /viewBox="120 70 162 252"/);
  assert.ok(KASGATE_PAY_AUTO_JS.includes('viewBox: KASGATE_MARK_VIEWBOX'));
  for (const pts of officialMarkPoints()) assert.ok(KASGATE_PAY_AUTO_JS.includes('"' + pts + '"'), pts);
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write/.test(KASGATE_PAY_AUTO_JS));
});

test("auto.js: modal header and footer carry the official KasGate mark", () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  const sheet = sheetOf(body);
  const brand = findAll(sheet, (n) => (n.className || "").split(" ").includes("brand"))[0];
  const headerMarks = kasgateMarks(brand);
  assert.equal(headerMarks.length, 1);
  assertOfficialKasGateMark(headerMarks[0]);
  assert.equal(kaspaCoins(brand).length, 0, "header no longer shows the Kaspa coin next to KasGate Pay");
  assert.match(brand.textContent, /KasGate Pay/);
  const foot = findAll(sheet, (n) => (n.className || "").split(" ").includes("foot"))[0];
  const lockups = findAll(foot, (n) => n.hasAttribute("data-kasgate-brand-lockup"));
  assert.equal(lockups.length, 1);
  assertOfficialKasGateMark(kasgateMarks(lockups[0])[0]);
  assert.match(lockups[0].textContent, /Powered by KasGate/);
  assert.match(foot.textContent, /Non-custodial/);
  api.close();
});

test("auto.js: embeddable Pay with KasGate Pay button carries the official Kaspa coin mark", () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  const price = new FakeEl("span");
  price.setAttribute("data-kasgate-price", "9.99");
  price.setAttribute("data-kasgate-item", "Sticker");
  price.parentNode = body;
  const root = new FakeEl("div");
  root.querySelectorAll = (sel) => (String(sel).includes("data-kasgate-price") ? [price] : []);
  api.scan(root);
  const host = findAll(body, (n) => n.hasAttribute("data-kasgate-pay-button"))[0];
  assert.ok(host, "button injected next to the price");
  const button = findAll(host, (n) => n.tagName === "BUTTON")[0];
  assert.match(button.textContent, /Pay with KasGate Pay/);
  const coins = kaspaCoins(button);
  assert.equal(coins.length, 1, "button shows the official Kaspa coin mark");
  assert.equal(coins[0].ns, "http://www.w3.org/2000/svg");
  assert.equal(coins[0].getAttribute("viewBox"), KASPA_COIN_VIEWBOX);
  const coinPath = coins[0].children.find((c) => c.tagName === "PATH");
  assert.equal(coinPath.getAttribute("d"), KASPA_COIN_PATH);
  assert.equal(coinPath.getAttribute("fill"), KASPA_GREEN);
  assert.equal(kasgateMarks(button).length, 0, "button does not show the KasGate mark");
  assert.equal(findAll(button, (n) => (n.className || "").split(" ").includes("kgm")).length, 0, "button has no contrast tile");

  // The modal header, footer and confirmed / settled views keep the official KasGate mark.
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  const sheet = sheetOf(body);
  const brand = findAll(sheet, (n) => (n.className || "").split(" ").includes("brand"))[0];
  assert.equal(kasgateMarks(brand).length, 1);
  assertOfficialKasGateMark(kasgateMarks(brand)[0]);
  const foot = findAll(sheet, (n) => (n.className || "").split(" ").includes("foot"))[0];
  const lockups = findAll(foot, (n) => n.hasAttribute("data-kasgate-brand-lockup"));
  assert.equal(lockups.length, 1);
  assertOfficialKasGateMark(kasgateMarks(lockups[0])[0]);
  api.close();
});

test("auto.js: confirmed-on-Kaspa and USDC settled views carry the subtle KasGate lockup", async () => {
  const { api, root } = await openOneOutputUsdc((n) =>
    n <= 1
      ? { buyer_kas_txid: L1_TXID, status: "exchanging", provider_status: "exchanging" }
      : { buyer_kas_txid: L1_TXID, swap_tx_hash: L1_TXID, merchant_stablecoin_tx_hash: PAYOUT_HASH, status: "finished", provider_status: "finished", settled_at: new Date().toISOString() },
  );
  await sleep(3200);
  const view = byAttr(root, "data-kasgate-kaspa-received");
  assert.ok(!isHidden(view));
  assert.equal(view.getAttribute("data-state"), "received");
  let lockups = findAll(view, (n) => n.hasAttribute("data-kasgate-brand-lockup"));
  assert.equal(lockups.length, 1);
  assertOfficialKasGateMark(kasgateMarks(lockups[0])[0]);
  assert.match(lockups[0].textContent, /Powered by KasGate/);
  await sleep(3200);
  assert.equal(view.getAttribute("data-state"), "settled");
  assert.equal(byAttr(root, "data-kasgate-kaspa-received-title").textContent, "USDC settled");
  lockups = findAll(view, (n) => n.hasAttribute("data-kasgate-brand-lockup"));
  assert.equal(lockups.length, 1);
  assertOfficialKasGateMark(kasgateMarks(lockups[0])[0]);
  api.close();
});

test("auto.js: Kaspa coin mark is kept on KAS payment actions (simulate, quote)", () => {
  const { api, body } = loadAutoJs((path) => (path === "/api/pay/config" ? [200, PAY_CONFIG] : [404, {}]));
  api.openCheckout({ amount: "49.99", item: "Hoodie" });
  const sheet = sheetOf(body);
  const coins = kaspaCoins(sheet);
  assert.ok(coins.length >= 1, "Kaspa coin still used for KAS actions");
  for (const c of coins) assert.equal(c.getAttribute("viewBox"), KASPA_COIN_VIEWBOX);
  api.close();
});
