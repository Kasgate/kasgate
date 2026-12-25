import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import test from "node:test";
import {
  COVENANT_PARAMS_CACHE_CONTROL,
  COVENANT_PARAMS_MAX_BYTES,
  STATIC_TN10_COVENANT_PARAMS,
  fetchCovenantParams,
  loadCovenantParams,
  parseCovenantParamsJson,
  proxyCovenantParams,
  resolveCovenantParamsBase,
  validateCovenantParamsText,
} from "./server/covenants-params-proxy.ts";
import { DELETE, GET, OPTIONS, PATCH, POST, PUT } from "../app/api/covenants/params/route.ts";

/** The exact /v1/covenants/params document PR #99's router emits (compact JSON, max_script_int = 2^63 - 1 as a bare integer). */
const REAL = readFileSync(new URL("./covenants-params.pr99.fixture.json", import.meta.url), "utf8");
const REAL_DOC = JSON.parse(REAL);
const GW = "http://gw.internal:8000";

function fakeFetch(status, body, headers = {}) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return new Response(body, { status, headers });
  };
  return { impl, calls };
}

/** The real document with one change applied to a deep copy (max_script_int stays textual so the copy is still valid JSON). */
function mutated(change) {
  const copy = structuredClone(REAL_DOC);
  change(copy);
  return JSON.stringify(copy)
    .replace(/"max_script_int":\d+/, '"max_script_int":9223372036854775807')
    .replace(/"max_fee_base_sompi":\d+/, '"max_fee_base_sompi":614891469123651653');
}

async function errorBody(response) {
  assert.equal(response.status, 502);
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("access-control-allow-origin"), "*");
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

test("the fixture is the PR #99 document: nested sections, pins and a 64-bit max_script_int", () => {
  assert.ok(REAL.includes('"max_script_int":9223372036854775807'));
  assert.equal(REAL_DOC.streaming.timeout_age_daa, 864000);
  assert.deepEqual(REAL_DOC.staking.unbond_paths, ["initiate_unbond", "complete_unbond"]);
  assert.deepEqual(REAL_DOC.vouchers.redeem_paths, ["redeem", "redeem_delegated"]);
  // Serialized Kaspa script public keys start with the 2-byte version prefix (0000 for version 0).
  assert.match(REAL_DOC.staking.slash_spk, /^0000[0-9a-f]{68}$/);
  const pins = REAL_DOC.contracts;
  const tags = [
    pins.streaming_vault.domain_tags[0],
    pins.node_staking_vault.domain_tags[0],
    ...pins.compute_voucher.domain_tags,
  ];
  for (const { tag, tag_hash } of tags) assert.equal(createHash("sha256").update(tag).digest("hex"), tag_hash);
});

test("200: passes the real document through byte-for-byte, keeps max_script_int exact, 60 second public HTTP cache", async () => {
  const { impl, calls } = fakeFetch(200, REAL, { "content-type": "application/json" });
  const response = await proxyCovenantParams({ baseUrl: GW, fetchImpl: impl });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), COVENANT_PARAMS_CACHE_CONTROL);
  assert.equal(COVENANT_PARAMS_CACHE_CONTROL, "public, max-age=60");
  assert.equal(response.headers.get("x-content-type-options"), "nosniff");
  const text = await response.text();
  assert.equal(text, REAL);
  assert.ok(text.includes('"max_script_int":9223372036854775807'));
  assert.ok(text.includes('"max_fee_base_sompi":614891469123651653'));
  assert.equal(calls[0].url, GW + "/v1/covenants/params");
  assert.equal(calls[0].init.redirect, "error");
  assert.equal(calls[0].init.method, "GET");
});

test("the strict reader keeps integers beyond 2^53 as bigint and rejects fractions, exponents and negatives", () => {
  const parsed = validateCovenantParamsText(REAL);
  assert.equal(parsed.max_script_int, 9223372036854775807n);
  assert.equal(parsed.max_fee_base_sompi, 614891469123651653n);
  assert.equal(parsed.min_out_sompi, 20000000);
  assert.equal(parseCovenantParamsJson("9007199254740991"), 9007199254740991);
  assert.equal(parseCovenantParamsJson("9007199254740992"), 9007199254740992n);
  for (const bad of ["1.5", "1e3", "-1", "01", "9223372036854775808", "NaN", "Infinity", "+1", ".5", "0x10"]) {
    assert.throws(() => parseCovenantParamsJson(bad), Error, bad);
  }
});

test("rejects non-200, non-JSON, non-object, wrong-network and empty payloads with a cacheless 502", async () => {
  const bad = [
    fakeFetch(500, REAL),
    fakeFetch(404, JSON.stringify({ error: "not_found" })),
    fakeFetch(200, "<html>oops</html>"),
    fakeFetch(200, ""),
    fakeFetch(200, JSON.stringify([REAL_DOC])),
    fakeFetch(200, "null"),
    fakeFetch(200, JSON.stringify("kaspa:testnet-10")),
    fakeFetch(200, JSON.stringify({ error: "boom" })),
    fakeFetch(200, JSON.stringify({ network: "kaspa:mainnet" })),
    fakeFetch(200, JSON.stringify({ network: "testnet-10" })),
    fakeFetch(200, JSON.stringify({ network: "kaspa:testnet-10" })),
  ];
  for (const { impl } of bad) await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: impl }));
});

test("schema: every required PR #99 field is enforced before anything is served or cached", async () => {
  // Positive control: the unmodified copy is valid, so every rejection below is caused by its own change.
  assert.equal(validateCovenantParamsText(mutated(() => undefined)).asset, "KAS");
  const bad = {
    "asset is not KAS": mutated((d) => (d.asset = "USDT")),
    "asset is a number": mutated((d) => (d.asset = 123)),
    "asset missing": mutated((d) => delete d.asset),
    "mainnet enabled": mutated((d) => (d.mainnet_enabled = true)),
    "mainnet flag missing": mutated((d) => delete d.mainnet_enabled),
    "mainnet network": mutated((d) => (d.network = "kaspa:mainnet")),
    "streaming missing": mutated((d) => delete d.streaming),
    "streaming domain missing": mutated((d) => delete d.streaming.domain_separator),
    "streaming domain not a tag": mutated((d) => (d.streaming.domain_separator = "nope")),
    "streaming timeout string": mutated((d) => (d.streaming.timeout_age_daa = "864000")),
    "streaming timeout zero": mutated((d) => (d.streaming.timeout_age_daa = 0)),
    "close path missing": mutated((d) => (d.streaming.close_paths = ["coop_close", "batch_close"])),
    "staking missing": mutated((d) => delete d.staking),
    "min stake missing": mutated((d) => delete d.staking.min_stake_sompi),
    "min stake negative": mutated((d) => (d.staking.min_stake_sompi = -5)),
    "min stake float": mutated((d) => (d.staking.min_stake_sompi = 1.5)),
    "min stake string": mutated((d) => (d.staking.min_stake_sompi = "1000000000")),
    "min stake null": mutated((d) => (d.staking.min_stake_sompi = null)),
    "min stake bool": mutated((d) => (d.staking.min_stake_sompi = true)),
    "unbond age missing": mutated((d) => delete d.staking.unbond_age_daa),
    "unbond paths missing complete": mutated((d) => (d.staking.unbond_paths = ["initiate_unbond"])),
    "slash paths empty": mutated((d) => (d.staking.slash_paths = [])),
    "staking domain missing": mutated((d) => delete d.staking.domain_separator),
    "vouchers missing": mutated((d) => delete d.vouchers),
    "voucher asset": mutated((d) => (d.vouchers.asset = "KRC20")),
    "transfer domain missing": mutated((d) => delete d.vouchers.transfer_domain_separator),
    "redemption domain missing": mutated((d) => delete d.vouchers.redemption_domain_separator),
    "expiry missing": mutated((d) => delete d.vouchers.expiry_age_daa),
    "compiler version missing": mutated((d) => delete d.compiler_version),
    "fee per mille missing": mutated((d) => delete d.fee_per_mille),
    "min out negative": mutated((d) => (d.min_out_sompi = -1)),
    "max script int missing": mutated((d) => delete d.max_script_int),
    "contracts missing": mutated((d) => delete d.contracts),
    "pin hash not hex": mutated((d) => (d.contracts.streaming_vault.source_sha256 = "zz")),
    "dispatch tag not hex": mutated((d) => (d.contracts.compute_voucher.entrypoints[0].dispatch_tag = "nothex!!")),
  };
  for (const [name, text] of Object.entries(bad)) {
    assert.throws(() => validateCovenantParamsText(text), Error, name);
    await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(200, text).impl }));
  }
});

test("schema: oversized, control-character, XSS and prototype-pollution payloads are never served", async () => {
  const hostile = {
    "xss in domain": mutated((d) => (d.streaming.domain_separator = "KasGate-<script>alert(1)<\/script>-v1")),
    "xss in compiler version": mutated((d) => (d.compiler_version = "<img src=x onerror=alert(1)>")),
    "html entity": mutated((d) => (d.fee_rule = "a &amp; b")),
    "quote in string": mutated((d) => (d.fee_rule = "a 'b'")),
    "100 KB string": mutated((d) => (d.compiler_version = "A".repeat(100_000))),
    "300 char string": mutated((d) => (d.fee_rule = "a".repeat(300))),
    "control character": mutated((d) => (d.fee_rule = "a" + String.fromCharCode(1) + "b")),
    "newline in string": mutated((d) => (d.fee_rule = "a\nb")),
    "non-ascii": mutated((d) => (d.fee_rule = "caf\u00e9")),
    "extra proto key": REAL.replace('{"network"', '{"__proto__":{"admin":true},"network"'),
    "extra constructor key": REAL.replace('{"network"', '{"constructor":{"prototype":{"x":1}},"network"'),
    "nested prototype key": REAL.replace('"streaming":{', '"streaming":{"prototype":1,'),
    "duplicate key": REAL.replace('{"network"', '{"asset":"KAS","network"'),
    "bad key characters": REAL.replace('{"network"', '{"Net work":1,"network"'),
    "trailing data": REAL + '{"a":1}',
    "trailing comma": REAL.replace('"asset":"KAS",', '"asset":"KAS",,'),
    "too deep": "[".repeat(50) + "]".repeat(50),
    "too many entries": "{" + Array.from({ length: 80 }, (_, i) => '"k' + i + '":1').join(",") + "}",
  };
  for (const [name, text] of Object.entries(hostile)) {
    assert.throws(() => validateCovenantParamsText(text), Error, name);
    await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(200, text).impl }));
  }
  // Nothing from a rejected payload leaks into Object.prototype.
  assert.equal({}.admin, undefined);
  assert.equal({}.x, undefined);
});

test("the static fallback matches the real PR #99 document and passes the same schema", () => {
  const text = JSON.stringify(STATIC_TN10_COVENANT_PARAMS, (key, value) => (typeof value === "bigint" ? "@@" + value + "@@" : value)).replace(/"@@(\d+)@@"/g, "$1");
  assert.deepEqual(validateCovenantParamsText(text), STATIC_TN10_COVENANT_PARAMS);
  const live = parseCovenantParamsJson(REAL);
  // The only live-only fields are the deployment's slash destination.
  delete live.staking.slash_address;
  delete live.staking.slash_spk;
  assert.deepEqual(live, STATIC_TN10_COVENANT_PARAMS);
});

test("validateCovenantParamsText accepts the real document and nothing else", () => {
  assert.equal(validateCovenantParamsText(REAL).network, "kaspa:testnet-10");
  assert.equal(validateCovenantParamsText("\n " + REAL + " \n").asset, "KAS");
  assert.throws(() => validateCovenantParamsText("[]"));
  assert.throws(() => validateCovenantParamsText("{}"));
  assert.throws(() => validateCovenantParamsText("   "));
});

test("size cap: a body at the cap is accepted, one byte over is a 502, and a huge content-length is refused early", async () => {
  const sized = (n) => REAL + " ".repeat(n - new TextEncoder().encode(REAL).length);
  const cap = 4000;
  const exact = sized(cap);
  assert.equal(new TextEncoder().encode(exact).length, cap);
  const ok = await proxyCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(200, exact).impl, maxBytes: cap });
  assert.equal(ok.status, 200);
  await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(200, sized(cap + 1)).impl, maxBytes: cap }));
  await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(200, REAL, { "content-length": "99999999" }).impl }));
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
  await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: impl, maxBytes: 1000 }));
  assert.ok(pulled < 10, "should stop reading soon after passing the cap, pulled " + pulled);
});

test("a refused redirect, a network failure and a missing base are all a 502", async () => {
  const redirecting = async () => {
    throw new TypeError("fetch failed: unexpected redirect");
  };
  await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: redirecting }));
  const down = async () => {
    throw new Error("connect ECONNREFUSED gw.internal:8000");
  };
  await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: down }));
  await errorBody(await proxyCovenantParams({ baseUrl: null }));
});

/** A throwaway local HTTP server; resolves with its base URL and a close function. */
async function serve(handler) {
  const server = createServer(handler);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  return { url: "http://127.0.0.1:" + port, close: () => new Promise((resolve) => server.close(resolve)) };
}

test("end to end over real HTTP: the real document is served byte-for-byte", async () => {
  const hits = [];
  const gw = await serve((req, res) => {
    hits.push(req.url);
    res.writeHead(200, { "content-type": "application/json" });
    res.end(REAL);
  });
  try {
    const response = await proxyCovenantParams({ baseUrl: gw.url });
    assert.equal(response.status, 200);
    assert.equal(await response.text(), REAL);
    assert.deepEqual(hits, ["/v1/covenants/params"]);
  } finally {
    await gw.close();
  }
});

test("end to end over real HTTP: a 302 redirect is refused (redirect: error), never followed, and is a 502", async () => {
  let targetHits = 0;
  const target = await serve((req, res) => {
    targetHits += 1;
    res.writeHead(200, { "content-type": "application/json" });
    res.end(REAL);
  });
  const redirector = await serve((req, res) => {
    res.writeHead(302, { location: target.url + "/v1/covenants/params" });
    res.end();
  });
  try {
    await errorBody(await proxyCovenantParams({ baseUrl: redirector.url }));
    await assert.rejects(() => fetchCovenantParams({ baseUrl: redirector.url }));
    assert.equal((await loadCovenantParams({ baseUrl: redirector.url })).source, "fallback");
    assert.equal(targetHits, 0, "the redirect target must never be requested");
  } finally {
    await redirector.close();
    await target.close();
  }
});

test("a hung upstream is aborted at the timeout and is a 502", async () => {
  const hanging = (url, init) =>
    new Promise((resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  const started = Date.now();
  await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: hanging, timeoutMs: 50 }));
  assert.ok(Date.now() - started < 2000);
});

test("loadCovenantParams: live document when reachable, fetched with cache: no-store and no revalidate hint", async () => {
  const { impl, calls } = fakeFetch(200, REAL);
  const loaded = await loadCovenantParams({ baseUrl: GW, fetchImpl: impl });
  assert.equal(loaded.source, "live");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].init.cache, "no-store");
  assert.equal(calls[0].init.next, undefined);
  assert.equal("next" in calls[0].init, false);
  assert.equal(loaded.params.staking.min_stake_sompi, 1_000_000_000);
  assert.equal(loaded.params.max_script_int, 9223372036854775807n);
});

test("loadCovenantParams: after a live 200, a 503 or unreachable gateway falls back immediately (nothing is cached)", async () => {
  assert.equal((await loadCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(200, REAL).impl })).source, "live");
  assert.equal((await loadCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(503, "{}").impl })).source, "fallback");
  assert.equal((await loadCovenantParams({ baseUrl: GW, fetchImpl: async () => { throw new Error("ECONNREFUSED"); } })).source, "fallback");
});

test("loadCovenantParams: falls back to the static testnet-10 defaults on any failure and never throws", async () => {
  const cases = [
    async () => {
      throw new Error("ECONNREFUSED");
    },
    fakeFetch(503, "{}").impl,
    fakeFetch(200, JSON.stringify({ network: "kaspa:mainnet" })).impl,
    fakeFetch(200, JSON.stringify({ network: "kaspa:testnet-10", asset: "KAS" })).impl,
    fakeFetch(200, "not json").impl,
  ];
  for (const fetchImpl of cases) {
    const loaded = await loadCovenantParams({ baseUrl: GW, fetchImpl });
    assert.equal(loaded.source, "fallback");
    assert.equal(loaded.params, STATIC_TN10_COVENANT_PARAMS);
  }
  const noBase = await loadCovenantParams({ baseUrl: null });
  assert.equal(noBase.source, "fallback");
});

test("static fallback is testnet-10, KAS only, with the documented defaults", () => {
  assert.equal(STATIC_TN10_COVENANT_PARAMS.network, "kaspa:testnet-10");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.asset, "KAS");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.mainnet_enabled, false);
  assert.equal(STATIC_TN10_COVENANT_PARAMS.staking.unbond_age_daa, 36000);
  assert.equal(STATIC_TN10_COVENANT_PARAMS.staking.min_stake_sompi, 10 * 100_000_000);
  assert.equal(STATIC_TN10_COVENANT_PARAMS.staking.min_stake_funding_sompi, 1_002_000_000);
  assert.deepEqual(STATIC_TN10_COVENANT_PARAMS.staking.unbond_paths, ["initiate_unbond", "complete_unbond"]);
  assert.equal(STATIC_TN10_COVENANT_PARAMS.streaming.domain_separator, "KasGate-Streaming-Vault-v1");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.vouchers.transfer_domain_separator, "KasGate-Compute-Voucher-Transfer-v1");
  assert.equal(STATIC_TN10_COVENANT_PARAMS.vouchers.expiry_age_daa, 864000);
});

test("route: GET proxies the gateway, other methods are 405 with Allow, OPTIONS is a CORS preflight", async () => {
  const gw = await serve((req, res) => {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(REAL);
  });
  const previous = process.env.GATEWAY_INTERNAL_URL;
  process.env.GATEWAY_INTERNAL_URL = gw.url;
  try {
    const ok = await GET();
    assert.equal(ok.status, 200);
    assert.equal(ok.headers.get("cache-control"), "public, max-age=60");
    assert.equal(await ok.text(), REAL);
  } finally {
    if (previous === undefined) delete process.env.GATEWAY_INTERNAL_URL;
    else process.env.GATEWAY_INTERNAL_URL = previous;
    await gw.close();
  }
  for (const handler of [POST, PUT, PATCH, DELETE]) {
    const response = handler();
    assert.equal(response.status, 405);
    assert.equal(response.headers.get("allow"), "GET, HEAD, OPTIONS");
    assert.equal(response.headers.get("cache-control"), "no-store");
  }
  const preflight = OPTIONS();
  assert.equal(preflight.status, 204);
  assert.equal(preflight.headers.get("access-control-allow-origin"), "*");
  assert.equal(preflight.headers.get("allow"), "GET, HEAD, OPTIONS");
});

test("Mainnet returns 200 available false with no-store directly and never calls the gateway or returns 502", async () => {
  const prev = process.env.NEXT_PUBLIC_KASPA_NETWORK;
  try {
    process.env.NEXT_PUBLIC_KASPA_NETWORK = "kaspa:mainnet";
    const expected = {
      available: false,
      network: "kaspa:mainnet",
      detail: "Covenant features are available on Testnet 10 only.",
    };
    const throwing = async () => {
      throw new TypeError("fetch failed");
    };
    const hanging = (url, init) =>
      new Promise((_, reject) => {
        init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    const cases = [
      fakeFetch(403, JSON.stringify({ error: "covenants_testnet_only" })),
      fakeFetch(403, JSON.stringify({ error: "forbidden" })),
      fakeFetch(404, JSON.stringify({ error: "not_found" })),
      fakeFetch(405, ""),
      fakeFetch(500, REAL),
      fakeFetch(502, "bad gateway"),
      fakeFetch(302, "", { location: "https://elsewhere.example/" }),
      fakeFetch(200, REAL),
      { impl: throwing, calls: [] },
      { impl: hanging, calls: [] },
    ];
    for (const c of cases) {
      const res = await proxyCovenantParams({ baseUrl: GW, fetchImpl: c.impl, timeoutMs: 30 });
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("cache-control"), "no-store");
      assert.deepEqual(await res.json(), expected);
      assert.equal(c.calls.length, 0, "Mainnet must not call the gateway");
    }
    for (const baseUrl of [null, undefined]) {
      const res = await proxyCovenantParams({ baseUrl });
      assert.equal(res.status, 200);
      assert.deepEqual(await res.json(), expected);
    }
    // Route handler delegates to the same proxy.
    const routeRes = await GET();
    assert.equal(routeRes.status, 200);
    assert.equal(routeRes.headers.get("cache-control"), "no-store");
    assert.deepEqual(await routeRes.json(), expected);

    // Testnet 10 keeps the previous behavior for a 403.
    process.env.NEXT_PUBLIC_KASPA_NETWORK = "kaspa:testnet-10";
    await errorBody(await proxyCovenantParams({ baseUrl: GW, fetchImpl: fakeFetch(403, JSON.stringify({ error: "covenants_testnet_only" })).impl }));
  } finally {
    if (prev === undefined) delete process.env.NEXT_PUBLIC_KASPA_NETWORK;
    else process.env.NEXT_PUBLIC_KASPA_NETWORK = prev;
  }
});
