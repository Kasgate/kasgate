import assert from "node:assert/strict";
import { createServer } from "node:http";
import test from "node:test";
import {
  OPENAPI_CACHE_CONTROL,
  proxyOpenApi,
  resolveOpenApiBase,
  sanitizeOpenApiText,
  validateOpenApiText,
} from "./server/openapi-proxy.ts";

const SPEC = { openapi: "3.1.0", info: { title: "KasGate", version: "1" }, paths: {} };
const YAML = "openapi: 3.1.0\ninfo:\n  title: KasGate\n  version: '1'\npaths: {}\n";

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
  const body = await response.json();
  assert.equal(body.error, "upstream_unavailable");
  assert.equal(typeof body.message, "string");
  return body;
}

test("resolveOpenApiBase prefers GATEWAY_INTERNAL_URL, then NEXT_PUBLIC_GATEWAY_URL, then the internal default", () => {
  assert.equal(resolveOpenApiBase({ GATEWAY_INTERNAL_URL: "http://gateway:8000/", NEXT_PUBLIC_GATEWAY_URL: "https://gw.example" }), "http://gateway:8000");
  assert.equal(resolveOpenApiBase({ GATEWAY_INTERNAL_URL: "  ", NEXT_PUBLIC_GATEWAY_URL: "https://gw.example//" }), "https://gw.example");
  assert.equal(resolveOpenApiBase({}), "http://gateway:8000");
  assert.equal(resolveOpenApiBase({ GATEWAY_INTERNAL_URL: "file:///etc/passwd" }), null);
  assert.equal(resolveOpenApiBase({ GATEWAY_INTERNAL_URL: "not a url" }), null);
});

test("JSON: 200 passes the spec through with cache, content type and the right upstream path", async () => {
  const { impl, calls } = fakeFetch(200, JSON.stringify(SPEC), { "content-type": "application/json" });
  const response = await proxyOpenApi("json", { baseUrl: "http://gw.internal:8000", fetchImpl: impl });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), OPENAPI_CACHE_CONTROL);
  assert.equal(OPENAPI_CACHE_CONTROL, "public, max-age=300, stale-while-revalidate=600");
  assert.deepEqual(await response.json(), SPEC);
  assert.equal(calls[0].url, "http://gw.internal:8000/v1/openapi.json");
  assert.equal(calls[0].init.redirect, "manual");
});

test("YAML: 200 passes the text through as application/yaml", async () => {
  const { impl, calls } = fakeFetch(200, YAML, { "content-type": "application/yaml" });
  const response = await proxyOpenApi("yaml", { baseUrl: "http://gw.internal:8000", fetchImpl: impl });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "application/yaml; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), OPENAPI_CACHE_CONTROL);
  assert.equal(await response.text(), YAML);
  assert.equal(calls[0].url, "http://gw.internal:8000/v1/openapi.yaml");
});

test("non-200 upstream answers become a 502 that never leaks the upstream URL", async () => {
  for (const status of [301, 404, 500, 503]) {
    const { impl } = fakeFetch(status, "Traceback at http://gw.internal:8000/secret", { location: "http://evil.example" });
    const body = await errorBody(await proxyOpenApi("json", { baseUrl: "http://gw.internal:8000", fetchImpl: impl }));
    assert.ok(!JSON.stringify(body).includes("gw.internal"));
    assert.ok(!JSON.stringify(body).includes("Traceback"));
  }
});

test("invalid JSON, a JSON array, empty YAML and an HTML page are rejected", async () => {
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, "{not json").impl }));
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, "[1,2]").impl }));
  await errorBody(await proxyOpenApi("yaml", { baseUrl: "http://x", fetchImpl: fakeFetch(200, "   \n").impl }));
  await errorBody(await proxyOpenApi("yaml", { baseUrl: "http://x", fetchImpl: fakeFetch(200, "<html>502 Bad Gateway</html>").impl }));
  assert.throws(() => validateOpenApiText("json", ""));
  assert.doesNotThrow(() => validateOpenApiText("yaml", YAML));
});

test("invalid UTF-8 is rejected", async () => {
  const { impl } = fakeFetch(200, new Uint8Array([0x7b, 0xff, 0xfe, 0x7d]));
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: impl }));
});

test("network errors and a missing base URL become a 502", async () => {
  const failing = async () => {
    throw new TypeError("fetch failed: connect ECONNREFUSED 10.0.0.5:8000");
  };
  const body = await errorBody(await proxyOpenApi("json", { baseUrl: "http://10.0.0.5:8000", fetchImpl: failing }));
  assert.ok(!JSON.stringify(body).includes("10.0.0.5"));
  await errorBody(await proxyOpenApi("yaml", { baseUrl: null, fetchImpl: failing }));
});

test("a declared or streamed body over the byte cap is refused", async () => {
  const declared = fakeFetch(200, JSON.stringify(SPEC), { "content-length": "999999999" });
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: declared.impl, maxBytes: 1024 }));

  let pulled = 0;
  let cancelled = false;
  const endless = new ReadableStream({
    pull(controller) {
      pulled += 1;
      controller.enqueue(new TextEncoder().encode('{"a":"' + "x".repeat(512) + '",'));
    },
    cancel() {
      cancelled = true;
    },
  });
  const streaming = async () => new Response(endless, { status: 200 });
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: streaming, maxBytes: 4096 }));
  assert.ok(cancelled, "stream should be cancelled once it passes the cap");
  assert.ok(pulled < 20, "reading should stop shortly after the cap, pulled " + pulled);
});

test("a slow upstream times out into a 502", async () => {
  const hanging = (_url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  const started = Date.now();
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: hanging, timeoutMs: 50 }));
  assert.ok(Date.now() - started < 2000);
});

test("end to end against a real local HTTP server", async () => {
  const server = createServer((req, res) => {
    if (req.url === "/v1/openapi.json") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(SPEC));
    } else if (req.url === "/v1/openapi.yaml") {
      res.writeHead(200, { "content-type": "application/yaml" });
      res.end(YAML);
    } else {
      res.writeHead(404);
      res.end();
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = "http://127.0.0.1:" + server.address().port;
  try {
    const json = await proxyOpenApi("json", { baseUrl: base });
    assert.equal(json.status, 200);
    assert.deepEqual(await json.json(), SPEC);
    const yaml = await proxyOpenApi("yaml", { baseUrl: base });
    assert.equal(yaml.status, 200);
    assert.equal(await yaml.text(), YAML);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("JSON that is not an OpenAPI/Swagger document is rejected, never cached", async () => {
  for (const doc of [{ error: "rate_limited" }, { detail: "Not Found" }, { openapi: 3 }, { openapi: "2.0" }, { info: {}, paths: {} }]) {
    await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, JSON.stringify(doc)).impl }));
  }
  const swagger = await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, JSON.stringify({ swagger: "2.0", paths: {} })).impl });
  assert.equal(swagger.status, 200);
  assert.throws(() => validateOpenApiText("json", '{"error":"x"}'));
  assert.doesNotThrow(() => validateOpenApiText("json", JSON.stringify(SPEC)));
});

test("YAML that is not an OpenAPI/Swagger document is rejected", async () => {
  for (const text of ["error: rate_limited\nmessage: slow down\n", "just some plain text", "info:\n  openapi: 3.1.0\n", "[1, 2]"]) {
    await errorBody(await proxyOpenApi("yaml", { baseUrl: "http://x", fetchImpl: fakeFetch(200, text).impl }));
  }
  for (const text of [YAML, "---\n" + YAML, "swagger: '2.0'\npaths: {}\n", "# comment\r\nopenapi: 3.1.0\r\npaths: {}\r\n"]) {
    const ok = await proxyOpenApi("yaml", { baseUrl: "http://x", fetchImpl: fakeFetch(200, text).impl });
    assert.equal(ok.status, 200, text);
  }
});

test("the 4 MiB cap: exactly 4 MiB is served, one byte more is refused (declared and streamed)", async () => {
  const MAX = 4 * 1024 * 1024;
  const pad = (size) => {
    const head = '{"openapi":"3.1.0","x":"';
    const tail = '"}';
    return head + "a".repeat(size - head.length - tail.length) + tail;
  };
  const exact = pad(MAX);
  assert.equal(new TextEncoder().encode(exact).length, MAX);
  const over = pad(MAX + 1);
  assert.equal(new TextEncoder().encode(over).length, MAX + 1);

  const ok = await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, exact).impl });
  assert.equal(ok.status, 200);
  assert.equal((await ok.text()).length, MAX);
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, over).impl }));

  // The same boundary with an honest Content-Length header.
  await errorBody(await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, over, { "content-length": String(MAX + 1) }).impl }));
  const declaredOk = await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, exact, { "content-length": String(MAX) }).impl });
  assert.equal(declaredOk.status, 200);
});

test('upstream redirects are never followed: redirect is "manual" and a 3xx becomes a 502', async () => {
  for (const format of ["json", "yaml"]) {
    const { impl, calls } = fakeFetch(302, "", { location: "http://169.254.169.254/latest/meta-data" });
    await errorBody(await proxyOpenApi(format, { baseUrl: "http://gw.internal:8000", fetchImpl: impl }));
    assert.equal(calls.length, 1);
    assert.equal(calls[0].init.redirect, "manual");
    assert.equal(calls[0].init.method, "GET");
  }
});

test("sanitizeOpenApiText strips dagvault.io and Testnet-10 only claims on Mainnet", () => {
  const dirtyJson = JSON.stringify({
    openapi: "3.1.0",
    info: { title: "KasGate", description: "Testnet-10 only gateway at https://gw-kasgate.dagvault.io" },
    servers: [{ url: "https://gw-kasgate.dagvault.io" }, { url: "https://gw-testnet.kasgate.app" }],
    paths: {},
  });
  const cleanMainnetJson = sanitizeOpenApiText("json", dirtyJson, false);
  assert.ok(!cleanMainnetJson.includes("dagvault.io"), "no dagvault.io on mainnet json");
  assert.ok(!/Testnet-10 only/i.test(cleanMainnetJson), "no Testnet-10 only on mainnet json");
  assert.ok(cleanMainnetJson.includes("https://gw.kasgate.app"), "mainnet json points to gw.kasgate.app");

  const dirtyYaml = [
    "openapi: 3.1.0",
    "info:",
    "  title: KasGate",
    "  description: Testnet-10 only spec hosted at https://gw-kasgate.dagvault.io",
    "servers:",
    "  - url: https://gw-kasgate.dagvault.io",
    "paths: {}",
  ].join("\n");
  const cleanMainnetYaml = sanitizeOpenApiText("yaml", dirtyYaml, false);
  assert.ok(!cleanMainnetYaml.includes("dagvault.io"), "no dagvault.io on mainnet yaml");
  assert.ok(!/Testnet-10 only/i.test(cleanMainnetYaml), "no Testnet-10 only on mainnet yaml");
  assert.ok(cleanMainnetYaml.includes("https://gw.kasgate.app"), "mainnet yaml points to gw.kasgate.app");

  const cleanTestnetYaml = sanitizeOpenApiText("yaml", dirtyYaml, true);
  assert.ok(!cleanTestnetYaml.includes("dagvault.io"), "no dagvault.io on testnet yaml");
  assert.ok(cleanTestnetYaml.includes("https://gw-testnet.kasgate.app"), "testnet yaml points to gw-testnet.kasgate.app");
});

test("JSON: 64 bit integers are preserved verbatim in the returned /openapi.json body", async () => {
  const raw = '{\n  "openapi": "3.1.0",\n  "info": { "title": "KasGate", "version": "1" },\n  "paths": {},\n  "x-limits": { "maximum": 9223372036854775808, "minimum": -9223372036854775808 }\n}\n';
  for (const isTestnet of [true, false]) {
    const response = await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, raw).impl, isTestnet });
    assert.equal(response.status, 200);
    const body = await response.text();
    assert.ok(body.includes("9223372036854775808"), "positive 64 bit integer kept");
    assert.ok(body.includes("-9223372036854775808"), "negative 64 bit integer kept");
    assert.ok(!body.includes("9223372036854776000"), "no rounded integer");
    assert.equal(body, raw, "raw UTF 8 text served unchanged");
  }
  const dirty = raw.replace('"title": "KasGate"', '"title": "KasGate at https://gw-kasgate.dagvault.io"');
  const cleaned = await proxyOpenApi("json", { baseUrl: "http://x", fetchImpl: fakeFetch(200, dirty).impl, isTestnet: false });
  const cleanedBody = await cleaned.text();
  assert.ok(!cleanedBody.includes("dagvault.io"));
  assert.ok(cleanedBody.includes("9223372036854775808"));
  assert.equal(cleanedBody, dirty.replace("https://gw-kasgate.dagvault.io", "https://gw.kasgate.app"));
});
