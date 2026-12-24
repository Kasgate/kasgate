import assert from "node:assert/strict";
import test from "node:test";
import {
  LISTING_GUARD_CODES,
  buildListingPayload,
  checkListingUpstreamUrl,
  mapListingFailure,
  proxyUrlFor,
  publicGatewayOrigin,
  safeNextPath,
  sanitizeSlugInput,
  suggestSlug,
  testSnippet,
  validateStepOne,
} from "./seller-listing.ts";
import { MCP_CLIENTS, MCP_DEFAULT_ENV, mcpClientConfig, mcpEnv, mcpNetworkId } from "./mcp-docs.ts";
import { extractErrorCode } from "./server/gateway-errors.ts";

const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$/;

test("suggestSlug makes gateway valid slugs from names", () => {
  assert.equal(suggestSlug("Weather Forecast API"), "weather-forecast-api");
  assert.equal(suggestSlug("  Café & Data!! "), "cafe-data");
  assert.equal(suggestSlug("AI"), "ai-api");
  assert.equal(suggestSlug("Go"), "go-api");
  assert.equal(suggestSlug("!!!"), "");
  const long = suggestSlug("word ".repeat(30));
  assert.ok(long.length <= 64 && SLUG_RE.test(long));
  for (const n of ["Weather Forecast API", "X1", "a b", "Hello_World 2"]) assert.match(suggestSlug(n), SLUG_RE, n);
});

test("sanitizeSlugInput keeps typing friendly and lowercase", () => {
  assert.equal(sanitizeSlugInput("My API_Name!"), "my-api-name");
  assert.equal(sanitizeSlugInput("a--b"), "a-b");
  assert.equal(sanitizeSlugInput("-lead"), "-lead");
});

test("upstream URL checks: public listings need https and a public host", () => {
  assert.equal(checkListingUpstreamUrl("https://api.example.com/v1", true).ok, true);
  assert.equal(checkListingUpstreamUrl("http://api.example.com/v1", true).publicOnly, true);
  assert.equal(checkListingUpstreamUrl("http://api.example.com/v1", false).ok, true);
  for (const bad of ["http://localhost:8000/x", "https://127.0.0.1/x", "https://192.168.1.4/x", "ftp://example.com", "not a url", "https://user:pw@api.example.com/"]) {
    assert.equal(checkListingUpstreamUrl(bad, true).ok, false, bad);
  }
});

test("step 1 validation reports field errors", () => {
  const ok = validateStepOne({ name: "Weather", slug: "weather-api", upstreamUrl: "https://api.example.com", description: "", category: "weather", headerName: "", headerValue: "", isPublicListed: true });
  assert.deepEqual(ok, {});
  const bad = validateStepOne({ name: "", slug: "-bad-", upstreamUrl: "https://localhost/x", description: "", category: "", headerName: "X API", headerValue: "v", isPublicListed: true });
  for (const k of ["name", "slug", "upstreamUrl", "header"]) assert.ok(bad[k], k);
});

test("payload matches POST /v1/endpoints fields", () => {
  const base = { name: " Weather ", slug: "weather-api", upstreamUrl: " https://api.example.com ", category: "weather", description: "Forecasts", headerName: "X-API-Key", headerValue: "secret", isPublicListed: true };
  const kas = buildListingPayload({ ...base, currency: "KAS", priceSompi: "100000000", priceUsdMicros: null });
  assert.deepEqual(kas, {
    name: "Weather",
    upstream_url: "https://api.example.com",
    allowed_methods: ["GET"],
    is_public_listed: true,
    upstream_headers: { "X-API-Key": "secret" },
    price_currency: "KAS",
    price_sompi: "100000000",
    slug: "weather-api",
    description: "Forecasts",
    category: "weather",
  });
  const usd = buildListingPayload({ ...base, currency: "USD", priceSompi: null, priceUsdMicros: "100000", headerName: "", headerValue: "" }, false);
  assert.equal(usd.price_currency, "USD");
  assert.equal(usd.price_usd_micros, "100000");
  assert.equal(usd.price_sompi, undefined);
  assert.equal(usd.is_public_listed, false);
  assert.deepEqual(usd.upstream_headers, {});
});

test("listing guard error codes and the admin approved 403 map to plain English with an unlisted fallback", () => {
  const cases = [
    [403, "public_listing_settled_payment_required", "public listing requires at least 1 settled payment(s) by this seller (currently 0)", "settled_payment_required"],
    [403, "public_listing_limit_reached", "a seller may have at most 5 active public listing(s) (currently 5)", "limit_reached"],
    [422, "public_listing_upstream_not_public", "upstream_url may not target a local host", "upstream_not_public"],
    [422, "public_listing_upstream_unreachable", "upstream_url did not answer the reachability check", "upstream_unreachable"],
    [403, undefined, "public directory listing is admin-approved only on this network", "admin_approved_only"],
  ];
  for (const [status, code, message, kind] of cases) {
    const f = mapListingFailure(status, code, message, true);
    assert.equal(f.kind, kind, message);
    assert.equal(f.offerUnlisted, true, message);
    assert.doesNotMatch(f.title + " " + f.message, /[\u2014\u2013]/, kind);
    assert.doesNotMatch((f.title + " " + f.message).replace(/\b\d+\b/g, ""), /[a-z]-[a-z]/i, kind + " prose hyphen: " + f.message);
  }
  // Without codes, message text alone still maps (older BFF responses).
  assert.equal(mapListingFailure(403, undefined, "public listing requires at least 1 settled payment(s) by this seller (currently 0)", true).kind, "settled_payment_required");
  assert.equal(mapListingFailure(422, undefined, "upstream_url did not answer the reachability check", true).kind, "upstream_unreachable");
  // A retry that was already unlisted never offers the unlisted fallback again.
  assert.equal(mapListingFailure(422, "public_listing_upstream_unreachable", "x", false).offerUnlisted, false);
  assert.equal(LISTING_GUARD_CODES.length, 4);
});

test("other create errors do not offer the unlisted fallback", () => {
  assert.equal(mapListingFailure(409, "kaspa_payout_required", "a Kaspa payout address is required to create GateKeeper 402 endpoints", true).kind, "payout_required");
  assert.equal(mapListingFailure(409, undefined, "slug is already taken", true).kind, "slug_taken");
  assert.equal(mapListingFailure(401, undefined, "Not signed in", true).kind, "signed_out");
  assert.equal(mapListingFailure(403, "csrf_rejected", "Cross-origin request rejected", true).kind, "other");
  const other = mapListingFailure(422, undefined, "price_sompi too small", true);
  assert.equal(other.kind, "other");
  assert.equal(other.offerUnlisted, false);
  assert.equal(other.message, "price_sompi too small");
});

test("BFF preserves listing guard detail.error_code from the gateway", () => {
  assert.equal(extractErrorCode(JSON.stringify({ detail: { error_code: "public_listing_limit_reached", message: "a seller may have at most 5 active public listing(s)" } })), "public_listing_limit_reached");
  assert.equal(extractErrorCode(JSON.stringify({ detail: { error: "kaspa_payout_required", message: "x" } })), "kaspa_payout_required");
  assert.equal(extractErrorCode(JSON.stringify({ detail: "public directory listing is admin-approved only on this network" })), undefined);
});

test("proxy URLs and snippets are network aware", () => {
  assert.equal(publicGatewayOrigin("http://localhost:8000", true), "https://gw-testnet.kasgate.app");
  assert.equal(publicGatewayOrigin("http://localhost:8000", false), "https://gw.kasgate.app");
  assert.equal(publicGatewayOrigin("https://gw.kasgate.app/", false), "https://gw.kasgate.app");
  assert.equal(proxyUrlFor("https://gw-testnet.kasgate.app", "weather-api"), "https://gw-testnet.kasgate.app/p/weather-api");
  assert.equal(testSnippet("https://gw.kasgate.app/p/weather-api"), 'curl -i "https://gw.kasgate.app/p/weather-api"');
});

test("safeNextPath only allows plain site paths", () => {
  assert.equal(safeNextPath("/sell"), "/sell");
  assert.equal(safeNextPath(null), "/dashboard");
  for (const bad of ["//evil.example", "https://evil.example", "/\\evil", "sell", "//evil.example?tab=showcase", "/a?b=c#frag", "/a?<b>"]) assert.equal(safeNextPath(bad), "/dashboard", bad);
  // A plain query string is kept so deep links such as /dashboard?tab=showcase survive sign in.
  assert.equal(safeNextPath("/a?b=c"), "/a?b=c");
  assert.equal(safeNextPath("/dashboard?tab=showcase"), "/dashboard?tab=showcase");
});

test("MCP configs carry the caps, allowlist and network for every client", () => {
  assert.deepEqual(MCP_CLIENTS.map((c) => c.id), ["claude", "cursor", "chatgpt"]);
  for (const c of MCP_CLIENTS) {
    for (const n of ["testnet", "mainnet"]) {
      const cfg = mcpClientConfig(c.id, n);
      for (const k of ["KASGATE_MAX_PER_PAYMENT_KAS", "KASGATE_DAILY_CAP_KAS", "KASGATE_ALLOWED_SLUGS", "KASGATE_NETWORK", "@kasgate/mcp-server"]) assert.ok(cfg.includes(k), c.id + " " + k);
      assert.ok(cfg.includes(n === "testnet" ? "gw-testnet.kasgate.app" : "https://gw.kasgate.app"), c.id + " " + n);
      const parsedEnv = c.id === "chatgpt" ? null : JSON.parse(cfg).mcpServers.kasgate.env;
      if (parsedEnv) assert.equal(parsedEnv.KASGATE_NETWORK, n === "testnet" ? "testnet-10" : "mainnet");
      else assert.ok(cfg.includes("KASGATE_NETWORK=" + (n === "testnet" ? "testnet-10" : "mainnet")), c.id + " " + n);
      assert.ok(!cfg.includes("kaspa:testnet-10") && !cfg.includes("kaspa:mainnet"), c.id + " uses bare network names");
      assert.ok(cfg.includes(n === "testnet" ? '"KASGATE_ALLOWED_SLUGS": "weather"' : '"KASGATE_ALLOWED_SLUGS": "weather"') || cfg.includes("KASGATE_ALLOWED_SLUGS=weather"), "example allowlist slug is weather");
      assert.ok(!cfg.includes("weather-forecast-api"));
    }
  }
  assert.equal(JSON.parse(mcpClientConfig("claude", "mainnet")).mcpServers.kasgate.command, "npx");
  assert.equal(mcpEnv("testnet").KASGATE_GATEWAY_URL, "https://gw-testnet.kasgate.app");
});

test("MCP network names match the Node MCP server (testnet-10 / mainnet) and the example slug is weather", () => {
  assert.equal(mcpNetworkId("testnet"), "testnet-10");
  assert.equal(mcpNetworkId("mainnet"), "mainnet");
  assert.equal(MCP_DEFAULT_ENV.allowedSlugs, "weather");
});

test("signed out create failure tells the seller to sign in and return, without promising saved details", () => {
  const f = mapListingFailure(401, undefined, "Not signed in", true);
  assert.equal(f.message, "Sign in to publish your listing and return here automatically.");
  assert.doesNotMatch(f.message, /still be here/);
});
