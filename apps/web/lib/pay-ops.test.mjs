import assert from "node:assert/strict";
import test from "node:test";
import { getRail } from "./kasgate-pay.ts";
import {
  checkExportQuery,
  checkOrdersQuery,
  checkRefundConfirmRequest,
  checkRefundRequest,
  dayToIso,
  hasItemizedReceipt,
  exportFileName,
  isRefundable,
  isValidRefundId,
  isValidTimestampParam,
  reconciliationStep,
  safePayoutUri,
  sessionPath,
} from "./pay-ops.ts";
import {
  PAY_OPS_MAX_REQUEST_BYTES,
  proxyPayOpsExport,
  proxyPayOpsJson,
  readCappedBytes,
  readOpsBody,
} from "./server/pay-ops-proxy.ts";
import { GATEKEEPER_HEALTH_MAX_BYTES, proxyGatekeeperHealth } from "./server/gatekeeper-health.ts";

const SID = "pay_" + "ab".repeat(16);
const KAS_ADDR = getRail("kas:kaspa").sampleAddress;
const EVM_ADDR = getRail("usdc:base").sampleAddress;
const GW = "http://gw.internal:8000";
const TOKEN = "kgs_" + "t".repeat(32);

function fakeFetch(status, body, headers = {}) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return new Response(body, { status, headers });
  };
  return { impl, calls };
}

/** A body stream that keeps producing 16 KiB chunks and records whether the reader cancelled it. */
function endlessStream() {
  const state = { cancelled: false, pulled: 0 };
  const stream = new ReadableStream({
    pull(controller) {
      state.pulled += 1;
      controller.enqueue(new Uint8Array(16 * 1024).fill(0x61));
    },
    cancel() {
      state.cancelled = true;
    },
  });
  return { stream, state };
}

test("refund request: asset, amounts, recipient per asset and reason are strictly validated", () => {
  assert.deepEqual(checkRefundRequest({ asset: "KAS" }), { ok: true, value: { asset: "KAS" } }, "full refund");
  const partial = checkRefundRequest({ asset: "KAS", amount_kas: "12.5", recipient_address: KAS_ADDR, reason: " damaged item " });
  assert.deepEqual(partial.value, { asset: "KAS", amount_kas: "12.5", recipient_address: KAS_ADDR, reason: "damaged item" });
  assert.equal(checkRefundRequest({ asset: "USDC", amount_usd: "9.99", recipient_address: EVM_ADDR }).ok, true);
  assert.equal(checkRefundRequest({ asset: "USDT", recipient_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" }).ok, false, "stablecoin refunds go to EVM addresses only");
  assert.equal(checkRefundRequest({ asset: "USDC", chain: "bnb" }).ok, true);
  assert.equal(checkRefundRequest({ asset: "USDC", chain: "kaspa" }).ok, false);
  const bad = [
    {},
    { asset: "BTC" },
    { asset: "kas" },
    { asset: "KAS", amount_kas: "1", amount_usd: "1" },
    { asset: "KAS", amount_kas: "0" },
    { asset: "KAS", amount_kas: "-1" },
    { asset: "KAS", amount_kas: "1e3" },
    { asset: "KAS", amount_kas: 5 },
    { asset: "KAS", amount_kas: "0.123456789" },
    { asset: "USDC", amount_usd: "1.999" },
    { asset: "USDC", amount_usd: "100000" },
    { asset: "KAS", recipient_address: EVM_ADDR },
    { asset: "USDC", recipient_address: KAS_ADDR },
    { asset: "KAS", recipient_address: "kaspa:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5" },
    { asset: "KAS", reason: "x".repeat(301) },
    { asset: "USDT", recipient_address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY" },
    { asset: "KAS", reason: "a\u0000b" },
    { asset: "KAS", session_id: SID },
    [],
    null,
  ];
  for (const b of bad) assert.equal(checkRefundRequest(b).ok, false, JSON.stringify(b));
});

test("refund confirm: exactly one of a payout tx hash or sandbox_simulate", () => {
  assert.deepEqual(checkRefundConfirmRequest({ sandbox_simulate: true }).value, { sandbox_simulate: true });
  for (const h of ["a".repeat(64), "A".repeat(64)]) assert.deepEqual(checkRefundConfirmRequest({ tx_hash: h }).value, { tx_hash: h });
  for (const b of [{}, { sandbox_simulate: false }, { tx_hash: "abc" }, { tx_hash: "a".repeat(64), sandbox_simulate: true }, { tx_hash: "0x" + "g".repeat(64) }, { tx_hash: "0x" + "A".repeat(64) }, { tx_hash: "5" + "J".repeat(86) }, { tx: "a".repeat(64) }]) {
    assert.equal(checkRefundConfirmRequest(b).ok, false, JSON.stringify(b));
  }
  assert.equal(isValidRefundId("rfd_" + "0a".repeat(16)), true);
  for (const id of ["", "../x", "a/b", "rf_0123abc", "rfd_0123abc", "rfd_" + "0A".repeat(16), "rfd_" + "0a".repeat(16) + "0", "-a"]) assert.equal(isValidRefundId(id), false, id);
  assert.equal(sessionPath(SID), "/v1/pay/orders/" + SID);
  assert.throws(() => sessionPath("pay_../../admin"));
});

test("orders and export queries are whitelisted and bounded", () => {
  const q = checkOrdersQuery(new URLSearchParams("status=kas_confirmed&order_id=ORD-1&from_ts=1765497600&to_ts=1765583999&limit=25&offset=50&evil=1"));
  assert.deepEqual(q.value, { status: "kas_confirmed", order_id: "ORD-1", from_ts: new Date(1765497600 * 1000).toISOString().replace(".000Z", "Z"), to_ts: new Date(1765583999 * 1000).toISOString().replace(".000Z", "Z"), limit: "25", offset: "50" });
  assert.deepEqual(checkOrdersQuery(new URLSearchParams("")).value, { limit: "50", offset: "0" });
  assert.equal(checkOrdersQuery(new URLSearchParams("from_ts=2026-12-01&to_ts=2026-12-11T23:59:59Z")).ok, true);
  for (const qs of ["status=paid", "order_id=%3Cx%3E", "limit=0", "limit=201", "offset=-1", "from_ts=yesterday", "from_ts=2&to_ts=1", "from_ts=2026-13-45"]) {
    assert.equal(checkOrdersQuery(new URLSearchParams(qs)).ok, false, qs);
  }
  const csv = checkExportQuery(new URLSearchParams("format=csv&status=reconciled&from_ts=1765497600"));
  assert.deepEqual(csv.value, { format: "csv", path: "/v1/pay/export.csv", query: { status: "reconciled", from_ts: new Date(1765497600 * 1000).toISOString().replace(".000Z", "Z") } });
  assert.equal(checkExportQuery(new URLSearchParams("format=json")).value.path, "/v1/pay/export.json");
  assert.equal(checkExportQuery(new URLSearchParams("format=xlsx")).ok, false);
  assert.equal(checkExportQuery(new URLSearchParams("format=csv&status=x")).ok, false);
  const dec1 = String(Date.UTC(2026, 11, 1) / 1000);
  const dec11end = String(Date.UTC(2026, 11, 12) / 1000 - 1);
  assert.equal(exportFileName("csv", { from_ts: dec1, to_ts: dec11end }), "kasgate-pay-orders_2026-12-01_2026-12-11.csv");
  assert.equal(exportFileName("json", { status: "reconciled" }, new Date("2026-12-12T00:00:00Z")), "kasgate-pay-orders_all_2026-12-12_reconciled.json");
  assert.equal(dayToIso("2026-12-01"), "2026-12-01T00:00:00Z");
  assert.equal(dayToIso("2026-12-11", true), "2026-12-11T23:59:59Z");
  assert.equal(dayToIso("12/01/2026"), null);
  assert.equal(exportFileName("csv", { from_ts: dayToIso("2026-12-01"), to_ts: dayToIso("2026-12-11", true) }), "kasgate-pay-orders_2026-12-01_2026-12-11.csv");
});

test("reconciliation track, refundability and payout URI safety", () => {
  assert.deepEqual(["pending", "kas_confirmed", "stablecoin_settled", "reconciled", "x"].map(reconciliationStep), [0, 1, 2, 3, -1]);
  assert.equal(isRefundable({ reconciliation_status: "pending" }), false);
  assert.equal(isRefundable({ reconciliation_status: "kas_confirmed" }), true);
  assert.equal(isRefundable({ reconciliation_status: "reconciled" }), true);
  assert.equal(isRefundable({ status: "pending", reconciliation_status: "pending" }), false);
  assert.equal(isRefundable({ status: "settled", reconciliation_status: "reconciled" }), true);
  assert.equal(hasItemizedReceipt({ status: "pending", kas_tx_id: null }), false);
  assert.equal(hasItemizedReceipt({ status: "settled", kas_tx_id: null }), true);
  assert.equal(hasItemizedReceipt({ kas_tx_id: "a".repeat(64) }), true);
  assert.equal(safePayoutUri(KAS_ADDR + "?amount=12.5&message=refund%20rf_1"), KAS_ADDR + "?amount=12.5&message=refund%20rf_1");
  for (const u of ["usdc:base:" + EVM_ADDR + "?amount=33.98&message=kasgate:v1:pay-refund:rfd_" + "0a".repeat(16), "usdt:bnb:" + EVM_ADDR + "?amount=1.25", "usdt:base:" + EVM_ADDR, "usdc:bnb:" + EVM_ADDR]) {
    assert.equal(safePayoutUri(u), u);
  }
  for (const u of ["ethereum:" + EVM_ADDR + "@8453/transfer?address=0x1&uint256=1", "usdc:solana:" + EVM_ADDR, "usdc:base:notanaddress", "solana:abc", "tron:abc"]) {
    assert.equal(safePayoutUri(u), null, u);
  }
  for (const u of ["javascript:alert(1)", "data:text/html,x", "kaspatest:<script>", "kaspa:qq", "https://evil", "kaspatest:q x", 5, null, "kaspatest:" + "q".repeat(600)]) {
    assert.equal(safePayoutUri(u), null, String(u).slice(0, 30));
  }
});

test("orders proxy: bearer, no-store, redirect error, whitelisted query and exact sompi strings", async () => {
  const doc = '{"orders":[{"session_id":"' + SID + '","reconciliation_status":"kas_confirmed","gross_sompi":12345678901234567890}],"total":1,"summary":{"order_count":1}}';
  const f = fakeFetch(200, doc, { "content-type": "application/json" });
  const res = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, query: { status: "kas_confirmed", limit: "50" }, baseUrl: GW, fetchImpl: f.impl });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("cache-control"), "no-store");
  const body = await res.json();
  assert.equal(body.orders[0].gross_sompi, "12345678901234567890", "64-bit sompi kept exact");
  const { url, init } = f.calls[0];
  assert.equal(url, GW + "/v1/pay/orders?status=kas_confirmed&limit=50");
  assert.equal(init.redirect, "error");
  assert.equal(init.cache, "no-store");
  assert.equal(init.headers.Authorization, "Bearer " + TOKEN);
  assert.ok(init.signal instanceof AbortSignal);
  const outside = await proxyPayOpsJson("/v1/merchants/me", { bearer: TOKEN, baseUrl: GW, fetchImpl: f.impl });
  assert.equal(outside.status, 502, "only /v1/pay/* is reachable");
  assert.equal(f.calls.length, 1);
});

test("orders proxy: failures map onto clean JSON errors that never echo the upstream", async () => {
  const cases = [
    [fakeFetch(302, "", { location: "http://169.254.169.254/" }), 502, "pay_upstream_error"],
    [fakeFetch(500, "Traceback (most recent call last): secret"), 502, "pay_upstream_error"],
    [fakeFetch(503, "{}", { "retry-after": "7" }), 503, "pay_upstream_error"],
    [fakeFetch(200, "[1,2]"), 502, "pay_upstream_error"],
    [fakeFetch(200, "not json"), 502, "pay_upstream_error"],
    [fakeFetch(200, "\"string\""), 502, "pay_upstream_error"],
  ];
  for (const [f, status, code] of cases) {
    const res = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, baseUrl: GW, fetchImpl: f.impl });
    assert.equal(res.status, status);
    const text = await res.text();
    assert.equal(JSON.parse(text).code, code);
    assert.ok(!text.includes("gw.internal") && !text.includes("Traceback") && !text.includes("169.254"), text);
  }
  const unavailable = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(404, '{"detail":"Not Found"}').impl, notFoundMeansUnavailable: true });
  assert.equal(unavailable.status, 503);
  assert.equal((await unavailable.json()).code, "pay_unavailable");
  const notFound = await proxyPayOpsJson(sessionPath(SID), { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(404, '{"detail":"order not found"}').impl });
  assert.equal(notFound.status, 404);
  assert.equal((await notFound.json()).error, "order not found");
  const invalid = await proxyPayOpsJson(sessionPath(SID) + "/refunds", {
    method: "POST",
    bearer: TOKEN,
    body: { asset: "KAS" },
    baseUrl: GW,
    fetchImpl: fakeFetch(422, '{"detail":[{"loc":["body","amount_kas"],"msg":"exceeds refundable balance"}],"error":"refund_exceeds_balance"}').impl,
  });
  assert.equal(invalid.status, 422);
  assert.deepEqual(await invalid.json(), { error: "amount_kas: exceeds refundable balance", code: "refund_exceeds_balance" });
  const thrown = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, baseUrl: GW, fetchImpl: async () => { throw new TypeError("fetch failed: redirect mode is set to error"); } });
  assert.equal(thrown.status, 502);
  assert.equal((await thrown.json()).code, "pay_upstream_unreachable");
  const unauth = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(401, '{"detail":"bad token"}').impl });
  assert.equal(unauth.status, 401);
});

test("orders proxy: the streaming byte cap cancels an endless upstream body", async () => {
  const { stream, state } = endlessStream();
  const res = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, baseUrl: GW, maxBytes: 64 * 1024, fetchImpl: async () => new Response(stream, { status: 200 }) });
  assert.equal(res.status, 502);
  assert.equal((await res.json()).code, "pay_upstream_too_large");
  assert.equal(state.cancelled, true);
  assert.ok(state.pulled < 10, "stopped reading early");
  const declared = await proxyPayOpsJson("/v1/pay/orders", { bearer: TOKEN, baseUrl: GW, maxBytes: 10, fetchImpl: fakeFetch(200, "{}", { "content-length": "999999" }).impl });
  assert.equal(declared.status, 502);
  await assert.rejects(readCappedBytes(endlessStream().stream, 1000), /too_large/);
});

test("refund POST bodies are read through an 8 KB cap", async () => {
  const ok = await readOpsBody(new Request("http://x/", { method: "POST", body: JSON.stringify({ asset: "KAS" }) }));
  assert.deepEqual(ok, { asset: "KAS" });
  assert.equal(await readOpsBody(new Request("http://x/", { method: "POST", body: "x".repeat(PAY_OPS_MAX_REQUEST_BYTES + 1) })), null);
  assert.equal(await readOpsBody(new Request("http://x/", { method: "POST", body: "[1]" })), null);
  assert.equal(await readOpsBody(new Request("http://x/", { method: "POST", body: "{bad" })), null);
  assert.equal(await readOpsBody(new Request("http://x/", { method: "POST" })), null);
});

test("export proxy: CSV / JSON attachments with no-store; invalid bodies rejected", async () => {
  const f = fakeFetch(200, "session_id,order_id,status\n" + SID + ",ORD-1,reconciled\n", { "content-type": "text/csv" });
  const res = await proxyPayOpsExport("/v1/pay/export.csv", "csv", "kasgate-pay-orders_all.csv", { bearer: TOKEN, query: { status: "reconciled" }, baseUrl: GW, fetchImpl: f.impl });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("content-type"), "text/csv; charset=utf-8");
  assert.equal(res.headers.get("content-disposition"), 'attachment; filename="kasgate-pay-orders_all.csv"');
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.ok((await res.text()).startsWith("session_id,order_id,status"));
  assert.equal(f.calls[0].url, GW + "/v1/pay/export.csv?status=reconciled");
  assert.equal(f.calls[0].init.headers.Accept, "text/csv");
  assert.equal(f.calls[0].init.redirect, "error");
  const json = await proxyPayOpsExport("/v1/pay/export.json", "json", 'evil"name\r\n.json', { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(200, '{"orders":[]}').impl });
  assert.equal(json.headers.get("content-disposition"), 'attachment; filename="evil_name__.json"');
  const badJson = await proxyPayOpsExport("/v1/pay/export.json", "json", "x.json", { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(200, "{nope").impl });
  assert.equal(badJson.status, 502);
  const badUtf8 = await proxyPayOpsExport("/v1/pay/export.csv", "csv", "x.csv", { bearer: TOKEN, baseUrl: GW, fetchImpl: async () => new Response(new Uint8Array([0xff, 0xfe, 0x00]), { status: 200 }) });
  assert.equal(badUtf8.status, 502);
  const { stream, state } = endlessStream();
  const huge = await proxyPayOpsExport("/v1/pay/export.csv", "csv", "x.csv", { bearer: TOKEN, baseUrl: GW, maxBytes: 100_000, fetchImpl: async () => new Response(stream, { status: 200 }) });
  assert.equal(huge.status, 502);
  assert.equal(state.cancelled, true);
  const off = await proxyPayOpsExport("/v1/pay/export.csv", "csv", "x.csv", { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(404, "{}").impl });
  assert.equal(off.status, 503);
});

const FEED = {
  status: "healthy",
  network: "kaspa:testnet-10",
  updated_at: "2026-12-11T08:00:00Z",
  canary_interval_seconds: 60,
  uptime_24h_pct: 99.85,
  spend_today_sompi: 240_000_000,
  daily_cap_sompi: 1_000_000_000,
  last_24h_runs: 1440,
  checks: [],
};

test("gatekeeper health (N1): redirect manual, 3xx rejected with 502, 64 KB streaming cap", async () => {
  const good = fakeFetch(200, JSON.stringify(FEED));
  const res = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: good.impl });
  assert.equal(res.status, 200);
  assert.equal((await res.json()).status, "healthy");
  assert.equal(good.calls[0].init.redirect, "manual");
  assert.equal(good.calls[0].init.cache, "no-store");
  for (const status of [301, 302, 307, 308]) {
    const r = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: fakeFetch(status, "", { location: "http://169.254.169.254/" }).impl });
    assert.equal(r.status, 502, String(status));
    assert.equal(r.headers.get("cache-control"), "no-store");
    assert.equal((await r.json()).status, "offline");
  }
  const opaque = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: async () => ({ type: "opaqueredirect", status: 0, ok: false, body: null, headers: new Headers() }) });
  assert.equal(opaque.status, 502);
  const { stream, state } = endlessStream();
  const big = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: async () => new Response(stream, { status: 200 }) });
  assert.equal(big.status, 502);
  assert.equal(state.cancelled, true);
  assert.ok(state.pulled <= Math.ceil(GATEKEEPER_HEALTH_MAX_BYTES / (16 * 1024)) + 2);
  const declared = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: fakeFetch(200, "{}", { "content-length": String(GATEKEEPER_HEALTH_MAX_BYTES + 1) }).impl });
  assert.equal(declared.status, 502);
  const down = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: fakeFetch(500, "x").impl });
  assert.equal(down.status, 200);
  assert.equal((await down.json()).status, "offline");
  const malformed = await proxyGatekeeperHealth({ url: "https://feed.example/health", fetchImpl: fakeFetch(200, '{"status":"healthy"}').impl });
  assert.equal((await malformed.json()).status, "offline");
  const none = await proxyGatekeeperHealth({ url: null });
  assert.equal((await none.json()).status, "offline");
});

test("PR #102 alignment: export forwards order_id, timestamps go out as ISO-8601", () => {
  const e = checkExportQuery(new URLSearchParams("format=json&status=reconciled&order_id=ORD-1001&from_ts=2026-12-01&to_ts=2026-12-11"));
  assert.deepEqual(e.value, { format: "json", path: "/v1/pay/export.json", query: { status: "reconciled", order_id: "ORD-1001", from_ts: "2026-12-01T00:00:00Z", to_ts: "2026-12-11T23:59:59Z" } });
  assert.equal(checkExportQuery(new URLSearchParams("format=csv&order_id=%3Cscript%3E")).ok, false);
  const o = checkOrdersQuery(new URLSearchParams("from_ts=2026-12-01T00:00:00Z"));
  assert.equal(o.value.from_ts, "2026-12-01T00:00:00Z");
});

test("M1: export proxy forwards X-KasGate-Export-Truncated for CSV and JSON", async () => {
  for (const format of ["csv", "json"]) {
    const body = format === "csv" ? "session_id,order_id\n" : '{"orders":[],"truncated":true,"limit":10000}';
    for (const flag of ["true", "false", "TRUE"]) {
      const f = fakeFetch(200, body, { "x-kasgate-export-truncated": flag });
      const res = await proxyPayOpsExport("/v1/pay/export." + format, format, "kasgate-pay-orders." + format, { bearer: TOKEN, baseUrl: GW, fetchImpl: f.impl });
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("x-kasgate-export-truncated"), flag.toLowerCase());
      assert.equal(res.headers.get("access-control-expose-headers"), "X-KasGate-Export-Truncated, Content-Disposition");
      assert.equal(await res.text(), body);
    }
    const none = await proxyPayOpsExport("/v1/pay/export." + format, format, "x." + format, { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(200, body).impl });
    assert.equal(none.headers.get("x-kasgate-export-truncated"), null);
    const junk = await proxyPayOpsExport("/v1/pay/export." + format, format, "x." + format, { bearer: TOKEN, baseUrl: GW, fetchImpl: fakeFetch(200, body, { "x-kasgate-export-truncated": "yes" }).impl });
    assert.equal(junk.headers.get("x-kasgate-export-truncated"), null);
  }
});

test("N-c: timestamp params reject calendar rollovers such as 2026-02-31", () => {
  for (const ok of ["2026-02-28", "2028-02-29", "2026-12-31", "2026-12-01T00:00:00Z", "2026-04-30T23:59:59+07:00", "1765500000"]) assert.equal(isValidTimestampParam(ok), true, ok);
  for (const bad of ["2026-02-31", "2026-02-29", "2026-04-31", "2026-13-01", "2026-00-10", "2026-02-31T00:00:00Z", "2026-06-31T12:00:00+07:00"]) assert.equal(isValidTimestampParam(bad), false, bad);
});
