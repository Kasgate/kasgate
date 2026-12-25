import assert from "node:assert/strict";
import { createServer } from "node:http";
import test from "node:test";
import { proxyWellKnown, proxyWellKnownX402, validateX402Json, X402_CONTENT_TYPE } from "./server/well-known-x402-proxy.ts";

const DOC = { items: [{ slug: "kaspa-network", price_sompi: "1000000" }], total: 1 };
const BASE = "http://gw.internal:8000";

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
  assert.equal(response.headers.get("content-type"), X402_CONTENT_TYPE);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const text = await response.text();
  const body = JSON.parse(text);
  assert.equal(body.error, "x402_discovery_unavailable");
  for (const leak of ["gw.internal", "10.0.0.5", "Traceback", "ECONNREFUSED", "169.254", "http://", "https://", "gateway:8000"]) {
    assert.ok(!text.includes(leak), "leaked " + leak);
  }
  return body;
}

test("200 passes valid JSON through with the right upstream path and redirect error", async () => {
  const raw = JSON.stringify(DOC);
  const { impl, calls } = fakeFetch(200, raw, { "content-type": "application/json" });
  const response = await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: impl });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(await response.text(), raw);
  assert.equal(calls[0].url, BASE + "/.well-known/x402");
  assert.equal(calls[0].init.redirect, "error");
  assert.equal(calls[0].init.cache, "no-store");
});

test("non 200 upstream answers become a 502 that never leaks the upstream URL or body", async () => {
  for (const status of [301, 302, 403, 404, 405, 500, 502, 503]) {
    const { impl } = fakeFetch(status, "Traceback at http://gw.internal:8000/secret", { location: "http://169.254.169.254/" });
    await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: impl }));
  }
});

test("invalid JSON, arrays, null, empty bodies and HTML are rejected", async () => {
  for (const body of ["{not json", "[1,2]", "null", '"str"', "", "   ", "<html>oops</html>"]) {
    await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: fakeFetch(200, body).impl }));
  }
  assert.throws(() => validateX402Json("[1]"));
  validateX402Json(JSON.stringify(DOC));
});

test("invalid UTF-8 is rejected", async () => {
  const { impl } = fakeFetch(200, new Uint8Array([0x7b, 0xff, 0xfe, 0x7d]));
  await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: impl }));
});

test("network errors and a missing gateway URL become a 502", async () => {
  const failing = async () => {
    throw new TypeError("fetch failed: connect ECONNREFUSED 10.0.0.5:8000");
  };
  await errorBody(await proxyWellKnownX402({ baseUrl: "http://10.0.0.5:8000", fetchImpl: failing }));
  await errorBody(await proxyWellKnownX402({ baseUrl: null, fetchImpl: failing }));
});

test("a redirect error thrown by fetch becomes a 502", async () => {
  const redirecting = async () => {
    throw new TypeError("fetch failed: unexpected redirect to http://169.254.169.254/");
  };
  await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: redirecting }));
});

test("a body over the byte cap is refused (declared and streamed)", async () => {
  const declared = fakeFetch(200, JSON.stringify(DOC), { "content-length": "999999999" });
  await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: declared.impl, maxBytes: 1024 }));
  let cancelled = false;
  const endless = new ReadableStream({
    pull(controller) {
      controller.enqueue(new TextEncoder().encode('{"a":"' + "x".repeat(512) + '",'));
    },
    cancel() {
      cancelled = true;
    },
  });
  await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: async () => new Response(endless, { status: 200 }), maxBytes: 4096 }));
  assert.ok(cancelled);
});

test("a slow upstream times out into a 502", async () => {
  const hanging = (_url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  const started = Date.now();
  await errorBody(await proxyWellKnownX402({ baseUrl: BASE, fetchImpl: hanging, timeoutMs: 50 }));
  assert.ok(Date.now() - started < 2000);
});

test("end to end against a real local HTTP server, including an unreachable port", async () => {
  const server = createServer((req, res) => {
    if (req.url === "/.well-known/x402") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(DOC));
    } else {
      res.writeHead(404);
      res.end();
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  try {
    const ok = await proxyWellKnownX402({ baseUrl: "http://127.0.0.1:" + port });
    assert.equal(ok.status, 200);
    assert.deepEqual(await ok.json(), DOC);
    const missing = await proxyWellKnownX402({ baseUrl: "http://127.0.0.1:" + port + "/nope" });
    await errorBody(missing);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
  await errorBody(await proxyWellKnownX402({ baseUrl: "http://127.0.0.1:" + port }));
});

const DOCS = [
  ["x402", "/.well-known/x402", "x402_discovery_unavailable"],
  ["kasrelay.json", "/.well-known/kasrelay.json", "kasrelay_discovery_unavailable"],
  ["kasgate-keys.json", "/.well-known/kasgate-keys.json", "kasgate_keys_unavailable"],
];

async function docErrorBody(response, code) {
  assert.equal(response.status, 502);
  assert.equal(response.headers.get("content-type"), X402_CONTENT_TYPE);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const text = await response.text();
  assert.equal(JSON.parse(text).error, code);
  for (const leak of ["gw.internal", "10.0.0.5", "Traceback", "ECONNREFUSED", "http://", "https://", "gateway:8000"]) {
    assert.ok(!text.includes(leak), "leaked " + leak);
  }
}

test("every /.well-known document passes raw JSON through from its own upstream path", async () => {
  const raw = '{ "keys": [], "max": 9223372036854775808 }';
  for (const [doc, path] of DOCS) {
    const { impl, calls } = fakeFetch(200, raw, { "content-type": "application/json" });
    const response = await proxyWellKnown(doc, { baseUrl: BASE, fetchImpl: impl });
    assert.equal(response.status, 200, doc);
    assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
    assert.equal(await response.text(), raw);
    assert.equal(calls[0].url, BASE + path);
    assert.equal(calls[0].init.redirect, "error");
  }
});

test("every /.well-known document returns its own clean 502 on upstream failures", async () => {
  for (const [doc, , code] of DOCS) {
    for (const status of [302, 404, 500, 503]) {
      const { impl } = fakeFetch(status, "Traceback at http://gw.internal:8000/secret");
      await docErrorBody(await proxyWellKnown(doc, { baseUrl: BASE, fetchImpl: impl }), code);
    }
    await docErrorBody(await proxyWellKnown(doc, { baseUrl: BASE, fetchImpl: fakeFetch(200, "<html>nope</html>").impl }), code);
    await docErrorBody(await proxyWellKnown(doc, { baseUrl: BASE, fetchImpl: fakeFetch(200, "[1]").impl }), code);
    const failing = async () => {
      throw new TypeError("fetch failed: connect ECONNREFUSED 10.0.0.5:8000");
    };
    await docErrorBody(await proxyWellKnown(doc, { baseUrl: "http://10.0.0.5:8000", fetchImpl: failing }), code);
    await docErrorBody(await proxyWellKnown(doc, { baseUrl: null, fetchImpl: failing }), code);
    const hanging = (_url, init) =>
      new Promise((_resolve, reject) => {
        init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    await docErrorBody(await proxyWellKnown(doc, { baseUrl: BASE, fetchImpl: hanging, timeoutMs: 50 }), code);
  }
});
