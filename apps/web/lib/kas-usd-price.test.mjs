import assert from "node:assert/strict";
import test from "node:test";
import {
  fetchLiveKasUsd,
  formatKasFromUsd,
  formatKasUsdRate,
  formatUsdEquivalentFromSompi,
  parseGatewayKasUsd,
  parseKasPriceResponse,
} from "./kas-usd-price.ts";
import {
  KAS_USD_CACHE_CONTROL,
  KAS_USD_FAILURE_TTL_MS,
  KAS_USD_TTL_MS,
  getLiveKasUsd,
  kasUsdResponseBody,
  loadKasUsdFromGateway,
  resetKasUsdCache,
} from "./server/kas-usd-price.ts";

const BASE = "http://gw.internal:8000";

function config(rate, source = "oracle") {
  return JSON.stringify({ network: "kaspa:mainnet", kas_usd_rate: rate, kas_usd_rate_source: source, supported_rails: [] });
}

function fakeFetch(handler) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return handler(url, init, calls.length);
  };
  return { impl, calls };
}

test("parseGatewayKasUsd accepts the oracle rate from /v1/pay/config", () => {
  assert.equal(parseGatewayKasUsd(JSON.parse(config("0.02439402"))), 0.02439402);
  assert.equal(parseGatewayKasUsd({ kas_usd_rate: 0.025, kas_usd_rate_source: "oracle" }), 0.025);
});

test("parseGatewayKasUsd rejects fallback, missing, invalid, negative, NaN and out of bounds rates", () => {
  assert.equal(parseGatewayKasUsd(JSON.parse(config("0.10000000", "fallback"))), null);
  assert.equal(parseGatewayKasUsd({ kas_usd_rate: "0.02" }), null);
  for (const bad of ["", "abc", "-0.02", "0", "0.000", "1000", "1e-2", "NaN", "Infinity", null, undefined, {}, [], true, -1, 0, NaN, Infinity, 1000, 5000]) {
    assert.equal(parseGatewayKasUsd({ kas_usd_rate: bad, kas_usd_rate_source: "oracle" }), null, "bad rate " + String(bad));
  }
  for (const payload of [null, undefined, "0.02", 42, []]) {
    assert.equal(parseGatewayKasUsd(payload), null);
  }
});

test("parseKasPriceResponse reads the BFF body", () => {
  assert.equal(parseKasPriceResponse({ available: true, kas_usd: 0.025 }), 0.025);
  assert.equal(parseKasPriceResponse({ available: false, kas_usd: null }), null);
  assert.equal(parseKasPriceResponse({ available: true, kas_usd: -1 }), null);
  assert.equal(parseKasPriceResponse({ available: true, kas_usd: "0.025" }), null);
  assert.equal(parseKasPriceResponse(null), null);
});

test("fetchLiveKasUsd never throws and returns null on failure", async () => {
  const original = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response(JSON.stringify({ available: true, kas_usd: 0.025 }), { status: 200 });
    assert.equal(await fetchLiveKasUsd(), 0.025);
    globalThis.fetch = async () => new Response(JSON.stringify({ available: false, kas_usd: null }), { status: 200 });
    assert.equal(await fetchLiveKasUsd(), null);
    globalThis.fetch = async () => new Response("nope", { status: 500 });
    assert.equal(await fetchLiveKasUsd(), null);
    globalThis.fetch = async () => {
      throw new TypeError("fetch failed");
    };
    assert.equal(await fetchLiveKasUsd(), null);
  } finally {
    globalThis.fetch = original;
  }
});

test("loadKasUsdFromGateway calls /v1/pay/config with redirect error and a timeout signal", async () => {
  const { impl, calls } = fakeFetch(() => new Response(config("0.025"), { status: 200 }));
  assert.equal(await loadKasUsdFromGateway({ baseUrl: BASE + "/", fetchImpl: impl }), 0.025);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, BASE + "/v1/pay/config");
  assert.equal(calls[0].init.redirect, "error");
  assert.equal(calls[0].init.cache, "no-store");
  assert.ok(calls[0].init.signal instanceof AbortSignal);
});

test("loadKasUsdFromGateway returns null for upstream errors, bad bodies, fallback and unreachable gateway", async () => {
  const cases = [
    () => new Response(config("0.025"), { status: 503 }),
    () => new Response(config("0.025"), { status: 404 }),
    () => new Response("not json", { status: 200 }),
    () => new Response(config("0.1", "fallback"), { status: 200 }),
    () => new Response(config("-0.5"), { status: 200 }),
    () => new Response(config("NaN"), { status: 200 }),
    () => new Response("x".repeat(70 * 1024), { status: 200 }),
    () => {
      throw new TypeError("fetch failed");
    },
  ];
  for (const handler of cases) {
    const { impl } = fakeFetch(handler);
    assert.equal(await loadKasUsdFromGateway({ baseUrl: BASE, fetchImpl: impl }), null);
  }
  assert.equal(await loadKasUsdFromGateway({ baseUrl: null }), null);
});

test("loadKasUsdFromGateway times out a hanging upstream", async () => {
  const impl = (_url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  const started = Date.now();
  assert.equal(await loadKasUsdFromGateway({ baseUrl: BASE, fetchImpl: impl, timeoutMs: 50 }), null);
  assert.ok(Date.now() - started < 2000);
});

test("getLiveKasUsd caches for the TTL and shares concurrent reads", async () => {
  resetKasUsdCache();
  let clock = 1_000_000;
  const now = () => clock;
  const { impl, calls } = fakeFetch(() => new Response(config("0.025"), { status: 200 }));
  const opts = { baseUrl: BASE, fetchImpl: impl, now };
  const [a, b] = await Promise.all([getLiveKasUsd(opts), getLiveKasUsd(opts)]);
  assert.equal(a, 0.025);
  assert.equal(b, 0.025);
  assert.equal(calls.length, 1);
  clock += KAS_USD_TTL_MS - 1;
  assert.equal(await getLiveKasUsd(opts), 0.025);
  assert.equal(calls.length, 1);
  clock += 2;
  assert.equal(await getLiveKasUsd(opts), 0.025);
  assert.equal(calls.length, 2);
  resetKasUsdCache();
});

test("getLiveKasUsd caches failures briefly", async () => {
  resetKasUsdCache();
  let clock = 5_000_000;
  const now = () => clock;
  let fail = true;
  const { impl, calls } = fakeFetch(() => {
    if (fail) throw new TypeError("fetch failed");
    return new Response(config("0.03"), { status: 200 });
  });
  const opts = { baseUrl: BASE, fetchImpl: impl, now };
  assert.equal(await getLiveKasUsd(opts), null);
  fail = false;
  clock += KAS_USD_FAILURE_TTL_MS - 1;
  assert.equal(await getLiveKasUsd(opts), null);
  assert.equal(calls.length, 1);
  clock += 2;
  assert.equal(await getLiveKasUsd(opts), 0.03);
  assert.equal(calls.length, 2);
  resetKasUsdCache();
});

test("response body and cache header", () => {
  assert.deepEqual(kasUsdResponseBody(0.025), { available: true, kas_usd: 0.025 });
  assert.deepEqual(kasUsdResponseBody(null), { available: false, kas_usd: null });
  assert.equal(KAS_USD_CACHE_CONTROL, "public, max-age=60, stale-while-revalidate=120");
});

test("formatKasFromUsd formats clean KAS totals", () => {
  assert.equal(formatKasFromUsd(12, 0.025), "480.00");
  assert.equal(formatKasFromUsd(49, 0.025), "1,960.00");
  assert.equal(formatKasFromUsd(199, 0.025), "7,960.00");
  assert.equal(formatKasFromUsd(12, 0.1), "120.00");
  assert.equal(formatKasFromUsd(12, 0.02439402), "491.92");
  assert.equal(formatKasFromUsd(199, 0.02439402), "8,157.74");
  assert.equal(formatKasFromUsd(0.005, 0.02), "0.25");
  assert.equal(formatKasFromUsd(1, 0.3), "3.33");
});

test("formatKasFromUsd returns empty string for unusable inputs", () => {
  for (const rate of [0, -0.1, NaN, Infinity, 1000]) assert.equal(formatKasFromUsd(12, rate), "");
  for (const usd of [-1, NaN, Infinity]) assert.equal(formatKasFromUsd(usd, 0.025), "");
});

test("formatUsdEquivalentFromSompi handles sub cent, cent and dollar amounts", () => {
  // 0.10 KAS at $0.025 = $0.0025 -> sub cent
  assert.equal(formatUsdEquivalentFromSompi("10000000", 0.025), "<$0.01");
  assert.equal(formatUsdEquivalentFromSompi(10_000_000n, 0.025), "<$0.01");
  // 0.60 KAS at $0.025 = $0.015 -> rounds half up to ~$0.02
  assert.equal(formatUsdEquivalentFromSompi("60000000", 0.025), "~$0.02");
  // 0.40 KAS at $0.025 = $0.01
  assert.equal(formatUsdEquivalentFromSompi(40_000_000, 0.025), "~$0.01");
  // 50 KAS at $0.025 = $1.25
  assert.equal(formatUsdEquivalentFromSompi("5000000000", 0.025), "~$1.25");
  // 100,000 KAS at $0.025 = $2,500.00
  assert.equal(formatUsdEquivalentFromSompi("10000000000000", 0.025), "~$2,500.00");
  // beyond Number.MAX_SAFE_INTEGER sompi stays exact
  assert.equal(formatUsdEquivalentFromSompi("9223372036854775807", 0.025), "~$2,305,843,009.21");
});

test("formatUsdEquivalentFromSompi hides zero, invalid amounts and unusable rates", () => {
  assert.equal(formatUsdEquivalentFromSompi("0", 0.025), null);
  assert.equal(formatUsdEquivalentFromSompi(0, 0.025), null);
  for (const bad of ["", "-5", "1.5", "abc", -1, 1.5, NaN]) assert.equal(formatUsdEquivalentFromSompi(bad, 0.025), null);
  for (const rate of [0, -1, NaN, Infinity, 1000]) assert.equal(formatUsdEquivalentFromSompi("60000000", rate), null);
});

test("formatKasUsdRate shows a compact dash free rate", () => {
  assert.equal(formatKasUsdRate(0.025), "0.025");
  assert.equal(formatKasUsdRate(0.02439402), "0.024394");
  assert.equal(formatKasUsdRate(0.1), "0.10");
  assert.equal(formatKasUsdRate(0), "");
});

test("formatKasAmountForUri returns ungrouped 2 decimal amounts with no thousands separators", async () => {
  const { formatKasAmountForUri } = await import("./kas-usd-price.ts");
  const { kasDecimalToSompi } = await import("./kaspa-uri.ts");
  assert.equal(formatKasAmountForUri(12, 0.025), "480.00");
  assert.equal(formatKasAmountForUri(49, 0.025), "1960.00");
  assert.equal(formatKasAmountForUri(199, 0.025), "7960.00");
  assert.equal(formatKasAmountForUri(199, 0.02439402), "8157.74");
  assert.equal(formatKasAmountForUri(12, 0.1), "120.00");
  for (const usd of [12, 49, 199]) {
    for (const rate of [0.025, 0.02439402, 0.1, 0.0001]) {
      const amount = formatKasAmountForUri(usd, rate);
      assert.ok(!amount.includes(","), "comma in URI amount " + amount);
      assert.match(amount, /^[0-9]+\.[0-9]{2}$/);
      assert.ok(kasDecimalToSompi(amount) > 0n);
    }
  }
  // Display keeps separators while the URI form does not.
  assert.equal(formatKasFromUsd(49, 0.025), "1,960.00");
  assert.equal(formatKasFromUsd(199, 0.025), "7,960.00");
  for (const rate of [0, -0.1, NaN, Infinity, 1000]) assert.equal(formatKasAmountForUri(12, rate), "");
  for (const usd of [-1, NaN, Infinity]) assert.equal(formatKasAmountForUri(usd, 0.025), "");
});

test("checkout preview modal builds previewUri from the ungrouped URI amount", async () => {
  const { readFileSync } = await import("node:fs");
  const { formatKasAmountForUri } = await import("./kas-usd-price.ts");
  const source = readFileSync(new URL("../components/checkout-preview-modal.tsx", import.meta.url), "utf8");
  const sompiBlock = source.slice(source.indexOf("const previewSompi = useMemo("), source.indexOf("const previewUri = useMemo("));
  assert.ok(sompiBlock.includes("kasDecimalToSompi(kasAmountForUri)"), "preview sompi must come from the ungrouped kasAmountForUri");
  const uriBlock = source.slice(source.indexOf("const previewUri = useMemo("), source.indexOf("const plainPreviewAddress"));
  assert.ok(uriBlock.includes("buildKaspaQrUri("), "previewUri must be built by the canonical kaspa-qr helper");
  assert.ok(uriBlock.includes("amountSompi: previewSompi"), "previewUri must carry the sompi derived from kasAmountForUri");
  assert.ok(!uriBlock.includes("kasAmount}") && !sompiBlock.includes("kasAmount)"), "previewUri must not use the grouped display amount");
  assert.ok(source.includes("const kasAmountForUri = selectedAmounts.kasUri;"));
  assert.ok(source.includes("fetchPreviewQuote(currency, controller.signal)"));
  assert.doesNotMatch(source, /ILLUSTRATIVE_USD_PER_KAS|PREVIEW_USD_PER_UNIT|PREVIEW_USD_PER_KAS/);
  const address = "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e";
  for (const [usd, expected] of [[12, "480.00"], [49, "1960.00"], [199, "7960.00"]]) {
    const uri = address + "?amount=" + formatKasAmountForUri(usd, 0.025) + "&label=KasGatePreview";
    assert.equal(new URL(uri.replace("kaspa:", "kaspa://")).searchParams.get("amount"), expected);
    assert.ok(!uri.includes(","), "comma in preview URI " + uri);
  }
});
