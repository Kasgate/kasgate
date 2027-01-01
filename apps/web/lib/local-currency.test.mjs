import { KASPA_NETWORK } from "./config.ts";
import { parsePreviewQuote, fetchPreviewQuote, previewAmounts, previewCurrency, usdOnlyPreview, usdPreview } from "./preview-fx.ts";
import { getPreviewQuote, rememberPreviewQuote, resetPreviewQuoteCache } from "./server/preview-fx.ts";
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import {
  FIAT_CURRENCY_META,
  SUPPORTED_FIAT_CURRENCIES,
  STABLECOIN_USD_PEG_NOTE,
  formatFiatDisplay,
  formatFiatAndKas,
  validateFiatPriceInput,
} from "./fiat-currency.ts";
import {
  PAY_ORDER_REFUND_EXPORT_COLUMNS,
  payOrderExportRowsWithRefunds,
  sanitizeGatewayCsv,
  toCsv,
} from "./csv-export.ts";
import { checkCreatePaymentLinkBody } from "./pay-links.ts";
import { checkCreatePosChargeBody } from "./pos.ts";
import { checkCreateSessionRequest } from "./kasgate-pay.ts";
import { kasgatePayAutoJs } from "./kasgate-pay-auto-js.ts";
import { readFilingCurrency, buildFilingCurrencyUpdate } from "./types.ts";
import { resolveRefundStatus } from "./buyer-receipt.ts";

const webRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");

test("shared fiat and KAS formatter supports all 14 currencies and exact 8 decimal KAS", () => {
  assert.deepEqual(
    [...SUPPORTED_FIAT_CURRENCIES],
    ["USD", "EUR", "GBP", "CAD", "AUD", "JPY", "CHF", "NZD", "SGD", "HKD", "SEK", "NOK", "DKK", "RON"],
  );
  assert.equal(formatFiatDisplay("25", "EUR"), "€25.00 EUR");
  assert.equal(formatFiatDisplay("3500", "JPY"), "¥3500 JPY");
  assert.equal(formatFiatDisplay("19.9", "GBP"), "£19.90 GBP");
  assert.equal(formatFiatDisplay("12.5", "CAD"), "12.50 CAD");

  const combined = formatFiatAndKas({
    fiatAmount: "25.00",
    fiatCurrency: "EUR",
    sompi: "12345678900",
  });
  assert.equal(combined.fiat, "€25.00 EUR");
  assert.equal(combined.kas, "123.45678900 KAS");
  assert.equal(combined.combined, "€25.00 EUR (123.45678900 KAS)");

  assert.equal(validateFiatPriceInput("3500.50", "JPY").ok, false);
  assert.equal(validateFiatPriceInput("3500", "JPY").ok, true);
  assert.equal(validateFiatPriceInput("25.50", "EUR").ok, true);
});

test("merchant filing_currency helpers and validators accept all 14 currencies", () => {
  assert.equal(readFilingCurrency({ filing_currency: "EUR" }), "EUR");
  assert.equal(readFilingCurrency({ filing_currency: undefined }), null);
  assert.deepEqual(buildFilingCurrencyUpdate("JPY"), { filing_currency: "JPY" });

  const linkOk = checkCreatePaymentLinkBody({
    title: "Coffee",
    amount_mode: "fixed",
    fiat_amount: "3500",
    fiat_currency: "JPY",
    settlement_asset: "KAS",
  });
  assert.equal(linkOk.ok, true);

  const linkJpyFrac = checkCreatePaymentLinkBody({
    title: "Coffee",
    amount_mode: "fixed",
    fiat_amount: "3500.50",
    fiat_currency: "JPY",
    settlement_asset: "KAS",
  });
  assert.equal(linkJpyFrac.ok, false);

  const posOk = checkCreatePosChargeBody({ fiat_amount: "25.00", fiat_currency: "EUR", settlement_asset: "KAS" });
  assert.equal(posOk.ok, true);
  const posJpyFrac = checkCreatePosChargeBody({ fiat_amount: "500.50", fiat_currency: "JPY", settlement_asset: "KAS" });
  assert.equal(posJpyFrac.ok, false);

  const sessOk = checkCreateSessionRequest({
    merchant_id: "merch_1",
    fiat_amount: "25.00",
    fiat_currency: "EUR",
    settlement_asset: "KAS",
    settlement_chain: "kaspa",
    settlement_address: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya",
  });
  assert.equal(sessOk.ok, true);
  if (sessOk.ok) {
    assert.equal(sessOk.value.fiat_currency, "EUR");
    assert.equal(sessOk.value.fiat_amount, "25.00");
  }
});

test("all four buyer checkout surfaces format fiat price and exact 8 decimal KAS together", () => {
  const hosted = readFileSync(resolve(webRoot, "components/pay-v2-checkout.tsx"), "utf8");
  const preview = readFileSync(resolve(webRoot, "components/checkout-preview-modal.tsx"), "utf8");
  const pos = readFileSync(resolve(webRoot, "components/pos-counter.tsx"), "utf8");
  const autoJs = kasgatePayAutoJs("kaspa:mainnet");

  assert.match(hosted, /formatFiatAndKas/);
  assert.match(preview, /formatFiatAndKas/);
  assert.match(pos, /formatFiatAndKas/);
  assert.match(autoJs, /formatFiat\(/);
  assert.match(autoJs, /SUPPORTED_CURRENCIES/);
  assert.doesNotMatch(autoJs, /innerHTML/);
});

test("CSV column order appends filing_currency, kas_filing_rate_at_sale, kas_filing_rate_at_refund after USD refund columns", () => {
  const tail = PAY_ORDER_REFUND_EXPORT_COLUMNS.slice(-5);
  assert.deepEqual(tail, [
    "refund_kas_usd_rate",
    "refund_usd_value",
    "filing_currency",
    "kas_filing_rate_at_sale",
    "kas_filing_rate_at_refund",
  ]);

  const rows = payOrderExportRowsWithRefunds([
    {
      session_id: "pay_11111111111111111111111111111111",
      reconciliation_status: "reconciled",
      amount_usd: "25.00",
      kas_amount: "250.00000000",
      kas_usd_rate: "0.10000000",
      filing_currency: "EUR",
      kas_filing_rate_at_sale: "0.09200000",
      refunds: [
        {
          refund_id: "ref_1",
          status: "completed",
          asset: "KAS",
          refund_kas: "250.00000000",
          refund_kas_usd_rate: "0.11000000",
          refund_usd_value: "27.50",
          kas_filing_rate_at_refund: "0.10100000",
          completed_at: "2027-01-01T00:00:00Z",
          tx_hash: "a".repeat(64),
        },
      ],
    },
  ]);

  assert.equal(rows.length, 2);
  assert.equal(rows[0].filing_currency, "EUR");
  assert.equal(rows[0].kas_filing_rate_at_sale, "0.09200000");
  assert.equal(rows[0].kas_filing_rate_at_refund, null);
  assert.equal(rows[1].filing_currency, "EUR");
  assert.equal(rows[1].kas_filing_rate_at_sale, null);
  assert.equal(rows[1].kas_filing_rate_at_refund, "0.10100000");
});

test("CSV formula injection guard neutralizes = + - @ tab CR on every gateway column", () => {
  const header = [
    "timestamp_utc", "session_id", "order_id", "invoice_id", "reconciliation_status", "asset_rail",
    "gross_fiat_usd", "kas_amount", "kas_usd_spot_rate", "platform_fee_kas", "platform_fee_usd",
    "net_settlement_kas", "net_settlement_usd", "kas_tx_id", "settlement_tx_hash", "receipt_id",
    "refund_count", "refunded_kas", "refunded_usd", "refund_tx_hashes", "demo", "merchant_authenticated",
    "settlement_mode", "rail", "provider", "buyer_kas_txid", "swap_tx_hash", "merchant_stablecoin_tx_hash",
    "created_at", "confirmed_at", "fiat_amount", "fiat_currency", "settlement_asset", "settled_amount",
    "exchange_rate_snapshot", "kaspa_tx_hash", "bookkeeping_settlement_tx_hash", "row_type", "refund_id",
    "refund_txid", "refund_kas", "refund_date_utc", "refund_asset", "refund_asset_amount",
    "refund_kas_usd_rate", "refund_usd_value", "filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund",
  ];
  assert.equal(header.length, 49);
  const row = new Array(49).fill("ok");
  row[2] = "=CMD|' /C calc'!A0";
  row[3] = "+SUM(A1:A2)";
  row[15] = "-2+3";
  row[24] = "@HYPERLINK";
  row[31] = "\tEUR";
  row[46] = "EUR";
  row[37] = "order";

  const csv = header.join(",") + "\r\n" + row.map((v) => '"' + v + '"').join(",") + "\r\n";
  const sanitized = sanitizeGatewayCsv(csv);
  const lines = sanitized.trim().split("\r\n");
  assert.equal(lines.length, 2);
  assert.ok(lines[1].includes("'=CMD"), "must neutralize = in gateway column");
  assert.ok(lines[1].includes("'+SUM(A1:A2)"), "must neutralize + in gateway column");
  assert.ok(lines[1].includes("'-2+3"), "must neutralize - in gateway column");
  assert.ok(lines[1].includes("'@HYPERLINK"), "must neutralize @ in gateway column");
  assert.ok(lines[1].includes("'\tEUR"), "must neutralize tab in gateway column");
});

test("refund status helper honors gateway refund_status over local calculation", () => {
  assert.equal(
    resolveRefundStatus(
      { refund_status: "full", refunds: [{ status: "completed", asset: "KAS", refund_sompi: "99999999" }] },
      { network: "kaspa:mainnet", settlementChain: "kaspa", grossSompi: 100000000n, amountUsd: "10.00" },
    ),
    "full",
  );
});

test("disabled kUSDT coming soon on Mainnet option is removed from auto.js and dashboard", () => {
  const mainnetAutoJs = kasgatePayAutoJs("kaspa:mainnet");
  const testnetAutoJs = kasgatePayAutoJs("kaspa:testnet-10");
  assert.doesNotMatch(mainnetAutoJs, /Coming soon on Mainnet/);
  assert.ok(mainnetAutoJs.includes("if (KUSDT_ENABLED)"));
  assert.match(testnetAutoJs, /Testnet 10 experimental/);

  const stablePanel = readFileSync(resolve(webRoot, "components/stablecoin-settlement-panel.tsx"), "utf8");
  const sandbox = readFileSync(resolve(webRoot, "components/kasgate-pay-sandbox.tsx"), "utf8");
  assert.match(stablePanel, /KUSDT_TILE.enabled ?/);
  assert.match(sandbox, /KUSDT_TILE.enabled ?/);
});

test("gatekeeper docs have zero em dashes and stablecoin note has no dashes", () => {
  const gk = readFileSync(resolve(webRoot, "app/docs/gatekeeper/page.tsx"), "utf8");
  assert.equal(gk.includes("—"), false);
  assert.equal(STABLECOIN_USD_PEG_NOTE.includes("—"), false);
  assert.equal(STABLECOIN_USD_PEG_NOTE.includes("-"), false);
});

const previewQuoteFixture = (overrides = {}) => ({
  session_id: "pay_private_preview",
  settlement_address: "private address",
  network: KASPA_NETWORK,
  fiat_currency: "EUR",
  fiat_amount: "100.00",
  usd_fiat_rate: "1.20000000",
  kas_usd_rate: "0.05",
  kas_usd_rate_source: "oracle",
  rate_expires_at: new Date(Date.now() + 900_000).toISOString(),
  ...overrides,
});

const previewDay = (offset = 0) => new Date(Date.now() + offset * 86400_000).toISOString().slice(0, 10);
const previewXml = (day = previewDay()) =>
  '<Envelope><Cube><Cube time="' + day + '">' +
  "<Cube currency='USD' rate='1.2000'/><Cube currency='JPY' rate='200.00'/>" +
  '</Cube></Cube></Envelope>';

function previewFetch(calls = [], overrides = {}) {
  return async (url, init) => {
    calls.push({ url: String(url), init });
    if (String(url).endsWith("/v1/pay/config")) {
      if (overrides.configResponse) return overrides.configResponse();
      return new Response(JSON.stringify({ ...previewQuoteFixture(), ...overrides.config }));
    }
    if (overrides.referenceResponse) return overrides.referenceResponse();
    return new Response(overrides.xml ?? previewXml());
  };
}

test("preview reads and caches live rates without creating a checkout session", async () => {
  resetPreviewQuoteCache();
  const calls = [];
  const fetchImpl = previewFetch(calls);
  const opts = { baseUrl: "http://gw.internal:8000", fetchImpl };
  const [a, b] = await Promise.all([getPreviewQuote("EUR", opts), getPreviewQuote("EUR", opts)]);
  assert.equal(calls.length, 2);
  assert.ok(calls.every((call) => call.init.method === "GET" && call.init.body === undefined));
  assert.ok(calls.some((call) => call.url === "http://gw.internal:8000/v1/pay/config"));
  assert.equal(a.quote.usd_fiat_rate, "1.20000000");
  assert.equal(a.quote.kas_usd_rate, "0.05");
  assert.deepEqual(a, b);
  assert.deepEqual(Object.keys(a.quote).sort(), ["fiat_currency", "kas_usd_rate", "rate_expires_at", "usd_fiat_rate"]);
  await getPreviewQuote("EUR", opts);
  assert.equal(calls.length, 2);
  assert.equal((await getPreviewQuote("JPY", opts)).quote.usd_fiat_rate, "0.00600000");
  assert.equal(calls.length, 3, "the daily reference table is shared across currencies");

  resetPreviewQuoteCache();
  calls.length = 0;
  rememberPreviewQuote(previewQuoteFixture({ usd_fiat_rate: "1.15000000" }));
  assert.equal((await getPreviewQuote("EUR", opts)).quote.usd_fiat_rate, "1.15000000");
  assert.equal(calls.length, 0, "an existing checkout quote is reused");
  const later = await getPreviewQuote("EUR", { ...opts, now: () => Date.now() + 901_000 });
  assert.equal(later.quote.usd_fiat_rate, "1.20000000", "an expired checkout quote is replaced by live rates");
  assert.equal(calls.length, 2);
  resetPreviewQuoteCache();
});

test("preview calculates local fiat and exact KAS from the same gateway rates", () => {
  const eur = previewAmounts(12, "EUR", "1.20000000", "0.05");
  assert.deepEqual(eur, { fiatAmount: "10.00", fiatCurrency: "EUR", usdAmount: "12.00", kasUri: "240.00000000" });
  const jpy = previewAmounts(12, "JPY", "0.00600000", "0.05");
  assert.equal(jpy.fiatAmount, "2000");
  assert.equal(jpy.kasUri, "240.00000000");
  const rounded = previewAmounts(12, "GBP", "1.30000000", "0.07");
  assert.equal(rounded.fiatAmount, "9.23");
  assert.equal(rounded.usdAmount, "12.00");
  assert.equal(rounded.kasUri, "171.42857143");
  assert.equal(usdPreview(12, 0.05).kasUri, "240.00000000");
  for (const currency of SUPPORTED_FIAT_CURRENCIES.filter((c) => c !== "USD")) {
    assert.ok(previewAmounts(12, currency, "0.5", "0.05"));
  }
});

test("preview has no fallback rate when the gateway quote is unavailable or invalid", async () => {
  const cases = [
    { configResponse: async () => new Response("{}", { status: 503 }) },
    { configResponse: async () => { throw new Error("offline"); } },
    { configResponse: async () => new Response("not json") },
    { config: { kas_usd_rate_source: "fallback" } },
    { config: { network: "unknown" } },
    { referenceResponse: async () => new Response("", { status: 503 }) },
    { referenceResponse: async () => { throw new Error("offline"); } },
    { xml: "not xml" },
    { xml: previewXml(previewDay(-8)) },
    { xml: previewXml().replace("1.2000", "0") },
    { xml: previewXml().replace("1.2000", "-1") },
    { xml: "<!DOCTYPE Envelope>" + previewXml() },
  ];
  for (const change of cases) {
    resetPreviewQuoteCache();
    assert.equal(await getPreviewQuote("EUR", { baseUrl: "http://gw.internal:8000", fetchImpl: previewFetch([], change) }), null);
  }
  for (const change of [
    { usd_fiat_rate: undefined },
    { usd_fiat_rate: "0" },
    { fiat_currency: "GBP" },
    { rate_expires_at: new Date(Date.now() - 1000).toISOString() },
  ]) {
    assert.equal(parsePreviewQuote(previewQuoteFixture(change), "EUR"), null);
  }
  resetPreviewQuoteCache();
  assert.equal(await getPreviewQuote("GBP", { baseUrl: "http://gw.internal:8000", fetchImpl: previewFetch() }), null, "missing currency");
  resetPreviewQuoteCache();
  assert.deepEqual(usdPreview(12, null), usdOnlyPreview(12));

  assert.deepEqual(formatFiatAndKas({ fiatAmount: usdOnlyPreview(12).fiatAmount, fiatCurrency: "USD", kasAmount: null }), {
    fiat: "$12.00 USD", kas: null, combined: "$12.00 USD",
  });

  const original = globalThis.fetch;
  try {
    let requested = "";
    globalThis.fetch = async (url) => {
      requested = String(url);
      return new Response(JSON.stringify({ available: true, ...previewQuoteFixture(), valid_for_ms: 500_000 }));
    };
    assert.equal((await fetchPreviewQuote("EUR")).quote.usd_fiat_rate, "1.20000000");
    assert.equal(requested, "/api/pay/preview-quote?currency=EUR");
    assert.equal(await fetchPreviewQuote("GBP"), null);
    globalThis.fetch = async () => new Response(JSON.stringify({ available: false }));
    assert.equal(await fetchPreviewQuote("EUR"), null);
    globalThis.fetch = async () => { throw new Error("offline"); };
    assert.equal(await fetchPreviewQuote("EUR"), null);
  } finally {
    globalThis.fetch = original;
  }

  const preview = readFileSync(resolve(webRoot, "components/checkout-preview-modal.tsx"), "utf8");
  assert.match(preview, /fetchPreviewQuote\(currency, controller\.signal\)/);
  assert.match(preview, /usdOnlyPreview\(usd\)/);
  assert.doesNotMatch(preview, /PREVIEW_USD_PER_UNIT|PREVIEW_USD_PER_KAS|ILLUSTRATIVE_USD_PER_KAS|illustrative/i);
  assert.equal(previewCurrency("XXX"), null);
});

test("RON pricing, formatting, filing settings and Period & tax export", () => {
  assert.deepEqual(
    { ...FIAT_CURRENCY_META.RON },
    { code: "RON", symbol: "lei", name: "Romanian Leu", decimals: 2 },
  );
  assert.equal(formatFiatDisplay("12.5", "RON"), "12.50 lei RON");
  assert.equal(validateFiatPriceInput("12.5", "RON").ok, true);
  assert.equal(validateFiatPriceInput("12.555", "RON").ok, false);
  assert.equal(readFilingCurrency({ filing_currency: "RON" }), "RON");
  assert.deepEqual(buildFilingCurrencyUpdate("RON"), { filing_currency: "RON" });

  const link = checkCreatePaymentLinkBody({
    title: "Coffee",
    amount_mode: "fixed",
    fiat_amount: "12.50",
    fiat_currency: "RON",
    settlement_asset: "KAS",
  });
  assert.equal(link.ok, true);

  const session = checkCreateSessionRequest({
    merchant_id: "merch_1",
    fiat_amount: "12.50",
    fiat_currency: "RON",
    settlement_asset: "KAS",
    settlement_chain: "kaspa",
    settlement_address: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya",
  });
  assert.equal(session.ok, true);

  const autoJs = kasgatePayAutoJs("kaspa:mainnet");
  assert.match(autoJs, /"NOK", "DKK", "RON"/);
  assert.match(autoJs, /if \(c === "RON"\) return str \+ " lei RON";/);

  const rows = payOrderExportRowsWithRefunds([
    {
      session_id: "pay_11111111111111111111111111111111",
      reconciliation_status: "reconciled",
      amount_usd: "10.00",
      kas_amount: "100.00000000",
      kas_usd_rate: "0.10000000",
      filing_currency: "RON",
      kas_filing_rate_at_sale: "0.50000000",
      refunds: [
        {
          refund_id: "ref_1",
          status: "completed",
          asset: "KAS",
          refund_kas: "2.00000000",
          refund_kas_usd_rate: "0.12500000",
          refund_usd_value: "0.25",
          kas_filing_rate_at_refund: "0.62500000",
          completed_at: "2027-01-01T00:00:00Z",
          tx_hash: "a".repeat(64),
        },
      ],
    },
  ]);
  assert.equal(PAY_ORDER_REFUND_EXPORT_COLUMNS.length, 32);
  const csv = toCsv(PAY_ORDER_REFUND_EXPORT_COLUMNS, rows);
  const lines = sanitizeGatewayCsv(csv).trim().split(/\r?\n/);
  assert.ok(lines[0].endsWith("filing_currency,kas_filing_rate_at_sale,kas_filing_rate_at_refund"));
  assert.ok(lines[1].endsWith("RON,0.50000000,"));
  assert.ok(lines[2].endsWith("RON,,0.62500000"));
  assert.equal(sanitizeGatewayCsv(csv), sanitizeGatewayCsv(sanitizeGatewayCsv(csv)));
});
