import assert from "node:assert/strict";
import test from "node:test";
import {
  COVENANT_PARAMS_CACHE_CONTROL,
  COVENANT_PARAMS_MAX_BYTES,
  STATIC_TN10_COVENANT_PARAMS,
  loadCovenantParams,
  proxyCovenantParams,
  resolveCovenantParamsBase,
  validateCovenantParamsText,
} from "./server/covenants-params-proxy.ts";

const LIVE = { network: "kaspa:testnet-10", asset: "KAS", staking: { min_stake_sompi: 2_000_000_000, unbond_age_daa: 72_000 } };

function fakeFetch(status, body, headers = {}) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return new Response(body, { status, headers });
  };
  return { impl, calls };
}

async function errorBody(response) {
  assert.equal(response.status, 502);
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), "no-store");
  const text = await response.text();
  assert.ok(!text.includes("gw.internal"), "the upstream URL must not leak");
  const body = JSON.parse(text);
  assert.equal(body.error, "upstream_unavailable");
  assert.equal(typeof body.message, "string");
  return body;
}

test("resolveCovenantParamsBase prefers GATEWAY_INTERNAL_URL, then NEXT_PUBLIC_GATEWAY_URL, then the internal default", () => {
  assert.equal(resolveCovenantParamsBase({ GATEWAY_INTERNAL_URL: "http://gateway:8000/", NEXT_PUBLIC_GATEWAY_URL: "https://gw.example" }), "http://gateway:8000");
  assert.equal(resolveCovenantParamsBase({ GATEWAY_INTERNAL_URL: " ", NEXT_PUBLIC_GATEWAY_URL: "https://gw.example//" }), "https://gw.example");
  assert.equal(resolveCovenantParamsBase({}), "http://gateway:8000");
  assert.equal(resolveCovenantParamsBase({ GATEWAY_INTERNAL_URL: "file:///etc/passwd" }), null);
  assert.equal(resolveCovenantParamsBase({ GATEWAY_INTERNAL_URL: "not a url" }), null);
});

test("200: passes the document through with a 60 second public cache and the right upstream request", async () => {
  const { impl, calls } = fakeFetch(200, JSON.stringify(LIVE), { "content-type": "application/json" });
  const response = await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: impl });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), COVENANT_PARAMS_CACHE_CONTROL);
  assert.equal(COVENANT_PARAMS_CACHE_CONTROL, "public, max-age=60");
  assert.deepEqual(await response.json(), LIVE);
  assert.equal(calls[0].url, "http://gw.internal:8000/v1/covenants/params");
  assert.equal(calls[0].init.redirect, "error");
  assert.equal(calls[0].init.method, "GET");
});

test("rejects non-200, non-JSON, non-object, wrong-network and empty payloads with a cacheless 502", async () => {
  const bad = [
    fakeFetch(500, JSON.stringify(LIVE)),
    fakeFetch(404, JSON.stringify({ error: "not_found" })),
    fakeFetch(200, "<html>oops</html>"),
    fakeFetch(200, ""),
    fakeFetch(200, JSON.stringify([LIVE])),
    fakeFetch(200, "null"),
    fakeFetch(200, JSON.stringify("kaspa:testnet-10")),
    fakeFetch(200, JSON.stringify({ error: "boom" })),
    fakeFetch(200, JSON.stringify({ network: "kaspa:mainnet" })),
    fakeFetch(200, JSON.stringify({ network: "testnet-10" })),
  ];
  for (const { impl } of bad) await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: impl }));
});

test("validateCovenantParamsText accepts only a testnet-10 object", () => {
  assert.deepEqual(validateCovenantParamsText(JSON.stringify(LIVE)), LIVE);
  assert.throws(() => validateCovenantParamsText("[]"));
  assert.throws(() => validateCovenantParamsText("{}"));
});

test("size cap: a body at the cap is accepted, one byte over is a 502, and a huge content-length is refused early", async () => {
  const pad = (n) => {
    const head = '{"network":"kaspa:testnet-10","pad":"';
    const tail = '"}';
    return head + "a".repeat(n - head.length - tail.length) + tail;
  };
  const exact = pad(1000);
  assert.equal(new TextEncoder().encode(exact).length, 1000);
  const ok = await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: fakeFetch(200, exact).impl, maxBytes: 1000 });
  assert.equal(ok.status, 200);
  await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: fakeFetch(200, pad(1001)).impl, maxBytes: 1000 }));
  await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: fakeFetch(200, exact, { "content-length": "99999999" }).impl }));
  assert.equal(COVENANT_PARAMS_MAX_BYTES, 256 * 1024);
});

test("size cap: a chunked body without content-length is cut off while streaming", async () => {
  let pulled = 0;
  const stream = new ReadableStream({
    pull(controller) {
      pulled += 1;
      controller.enqueue(new TextEncoder().encode("x".repeat(400)));
      if (pulled > 50) controller.close();
    },
  });
  const impl = async () => new Response(stream, { status: 200 });
  await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: impl, maxBytes: 1000 }));
  assert.ok(pulled < 10, "should stop reading soon after passing the cap, pulled " + pulled);
});

test("a refused redirect, a network failure and a missing base are all a 502", async () => {
  const redirecting = async () => {
    throw new TypeError("fetch failed: unexpected redirect");
  };
  await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: redirecting }));
  const down = async () => {
    throw new Error("connect ECONNREFUSED gw.internal:8000");
  };
  await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: down }));
  await errorBody(await proxyCovenantParams({ baseUrl: null }));
});

test("a hung upstream is aborted at the timeout and is a 502", async () => {
  const hanging = (url, init) =>
    new Promise((resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  const started = Date.now();
  await errorBody(await proxyCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: hanging, timeoutMs: 50 }));
  assert.ok(Date.now() - started < 2000);
});

test("loadCovenantParams: live document when reachable", async () => {
  const { impl } = fakeFetch(200, JSON.stringify(LIVE));
  const loaded = await loadCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl: impl });
  assert.equal(loaded.source, "live");
  assert.deepEqual(loaded.params, LIVE);
});

test("loadCovenantParams: falls back to the static testnet-10 defaults on any failure and never throws", async () => {
  const cases = [
    async () => {
      throw new Error("ECONNREFUSED");
    },
    fakeFetch(503, "{}").impl,
    fakeFetch(200, JSON.stringify({ network: "kaspa:mainnet" })).impl,
    fakeFetch(200, "not json").impl,
  ];
  for (const fetchImpl of cases) {
    const loaded = await loadCovenantParams({ baseUrl: "http://gw.internal:8000", fetchImpl });
    assert.equal(loaded.source, "fallback");
    assert.equal(loaded.params, STATIC_TN10_COVENANT_PARAMS);
  }
  const noBase = await loadCovenantParams({ baseUrl: null });
  assert.equal(noBase.source, "fallback");
});

test("static fallback is testnet-10, KAS only, with the documented defaults", () => {
  assert.equal(STATIC_TN10_COVENANT_PARAMS.network, "kaspa:testnet-10");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.asset, "KAS");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.staking.unbond_age_daa, 36000);
  assert.equal(STATIC_TN10_COVENANT_PARAMS.staking.min_stake_sompi, 10 * 100_000_000);
  assert.equal(STATIC_TN10_COVENANT_PARAMS.streaming.domain_separator, "KasGate-Streaming-Vault-v1");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.vouchers.transfer_domain_separator, "KasGate-Compute-Voucher-Transfer-v1");
});
