import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";

test("API responses default to no-store while preserving deliberate public caching", async () => {
  const { register } = await import("../instrumentation.ts");
  const previous = process.env.NEXT_RUNTIME;
  process.env.NEXT_RUNTIME = "nodejs";
  await register();
  if (previous === undefined) delete process.env.NEXT_RUNTIME;
  else process.env.NEXT_RUNTIME = previous;

  const publicHeaders = {
    "/api/kas-price": "public, max-age=60, stale-while-revalidate=120",
    "/api/covenants/params": "public, max-age=60",
    "/api/other-public": "public, max-age=15",
  };
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://localhost");
    const mode = url.searchParams.get("mode") ?? "implicit";
    const custom = url.searchParams.get("cache");
    const cache = publicHeaders[url.pathname] ?? custom;
    const status = req.method === "POST" ? 405 : 200;
    const headers = { "Content-Type": "application/json" };
    if (cache !== null && cache !== undefined) headers["Cache-Control"] = cache;
    if (status === 405) headers.Allow = "GET, HEAD";

    if (mode === "object") res.writeHead(status, headers);
    else if (mode === "array") res.writeHead(status, Object.entries(headers).flat());
    else if (mode === "pairs") res.writeHead(status, Object.entries(headers));
    else if (mode === "reason") res.writeHead(status, "Custom", headers);
    else {
      res.statusCode = status;
      for (const [name, value] of Object.entries(headers)) res.setHeader(name, value);
    }
    res.end(JSON.stringify({ ok: status === 200 }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const origin = "http://127.0.0.1:" + server.address().port;
  const request = async (path, method = "GET") => {
    const response = await fetch(origin + path, { method });
    await response.text();
    return response;
  };
  try {
    for (const mode of ["implicit", "object", "array", "pairs", "reason"]) {
      const normal = await request("/api/pricing?mode=" + mode);
      assert.equal(normal.status, 200);
      assert.equal(normal.headers.get("cache-control"), "no-store", mode);

      const rejected = await request("/api/pricing?mode=" + mode, "POST");
      assert.equal(rejected.status, 405);
      assert.equal(rejected.headers.get("cache-control"), "no-store", mode);
      assert.equal(rejected.headers.get("allow"), "GET, HEAD");

      for (const [path, expected] of Object.entries(publicHeaders)) {
        assert.equal((await request(path + "?mode=" + mode)).headers.get("cache-control"), expected, path + " " + mode);
      }
      const withCache = (cache) => "/api/pricing?mode=" + mode + "&cache=" + encodeURIComponent(cache);
      assert.equal((await request(withCache("private, no-store, max-age=0"))).headers.get("cache-control"), "private, no-store, max-age=0");
      assert.equal((await request(withCache("max-age=60"))).headers.get("cache-control"), "no-store");
      assert.equal((await request(withCache(""))).headers.get("cache-control"), "no-store");
      assert.equal((await request(withCache("no-cache, no-transform"))).headers.get("cache-control"), "no-store, no-transform");
    }
    assert.equal((await request("/api")).headers.get("cache-control"), "no-store");
    assert.equal((await request("/api/?mode=implicit", "POST")).headers.get("cache-control"), "no-store");
    assert.equal((await request("/apix")).headers.get("cache-control"), null);
    assert.equal((await request("/about")).headers.get("cache-control"), null);
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
