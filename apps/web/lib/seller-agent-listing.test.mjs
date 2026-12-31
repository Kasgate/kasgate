import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  AGENT_CATEGORIES,
  AGENT_DESCRIPTION_MAX,
  publicDirectoryEntries,
  splitAgentUpdate,
  buildAgentListingPayload,
  confirmsAgentListing,
  mapAgentListingFailure,
  parseAgentListingBody,
  validateAgentListing,
} from "./seller-agent-listing.ts";
import { extractErrorMessage } from "./server/gateway-errors.ts";
import { stringifyWithIntegers } from "./safe-json.ts";

const good = () => ({
  name: "Research helper",
  framework: "Custom framework",
  category: "ai",
  connectionType: "mcp",
  logoUrl: "https://example.com/logo.png",
  description: "Answers research questions.",
  visibility: "public",
});

test("a complete agent draft has no errors, and optional fields may be empty", () => {
  assert.deepEqual(validateAgentListing(good()), {});
  assert.deepEqual(validateAgentListing({ ...good(), framework: "", category: "", logoUrl: "", description: "" }), {});
});

test("name is required", () => {
  assert.match(validateAgentListing({ ...good(), name: "   " }).name, /Enter a name/);
  assert.match(validateAgentListing({ ...good(), name: "x".repeat(121) }).name, /at most 120/);
});

test("connection type must be exactly one of rest, webhook, mcp, a2a", () => {
  for (const c of ["rest", "webhook", "mcp", "a2a"]) assert.equal(validateAgentListing({ ...good(), connectionType: c }).connectionType, undefined);
  for (const c of ["", "MCP", "grpc", "rest,mcp"]) assert.ok(validateAgentListing({ ...good(), connectionType: c }).connectionType);
});

test("logo URL must be https when given", () => {
  for (const u of ["http://example.com/a.png", "javascript:alert(1)", "data:image/png;base64,AAAA", "/logo.png", "https://user:pw@example.com/a.png", "https://localhost/a.png"]) {
    assert.ok(validateAgentListing({ ...good(), logoUrl: u }).logoUrl, u);
  }
  assert.equal(validateAgentListing({ ...good(), logoUrl: "https://cdn.example.com/a.png" }).logoUrl, undefined);
});

test("description and framework have length limits", () => {
  assert.equal(validateAgentListing({ ...good(), description: "d".repeat(AGENT_DESCRIPTION_MAX) }).description, undefined);
  assert.match(validateAgentListing({ ...good(), description: "d".repeat(AGENT_DESCRIPTION_MAX + 1) }).description, /at most 500/);
  assert.match(validateAgentListing({ ...good(), framework: "f".repeat(61) }).framework, /at most 60/);
});

test("visibility must be public or private", () => {
  assert.equal(validateAgentListing({ ...good(), visibility: "private" }).visibility, undefined);
  for (const v of ["", "Public", "unlisted"]) assert.ok(validateAgentListing({ ...good(), visibility: v }).visibility);
});

test("submit payload uses the proposed agent shape", () => {
  assert.deepEqual(buildAgentListingPayload({ ...good(), name: "  Research helper " }), {
    listing_type: "agent",
    agent: {
      name: "Research helper",
      framework: "Custom framework",
      category: "ai",
      connection_type: "mcp",
      logo_url: "https://example.com/logo.png",
      description: "Answers research questions.",
    },
    visibility: "public",
  });
  const minimal = buildAgentListingPayload({ ...good(), framework: "", category: " ", logoUrl: "", description: "", visibility: "private" });
  assert.deepEqual(minimal.agent, { name: "Research helper", framework: null, category: null, connection_type: "mcp", logo_url: null, description: null });
  assert.equal(minimal.visibility, "private");
  assert.throws(() => buildAgentListingPayload({ ...good(), connectionType: "grpc" }));
});

test("proxy accepts the proposed body and rejects unknown or invalid fields instead of dropping them", () => {
  const body = buildAgentListingPayload(good());
  assert.deepEqual(parseAgentListingBody(body), { ok: true, payload: body });
  assert.equal(parseAgentListingBody({ ...body, slug: "another-agent" }).ok, false);
  assert.equal(parseAgentListingBody({ ...body, agent: { ...body.agent, price: 1 } }).ok, false);
  assert.equal(parseAgentListingBody({ ...body, listing_type: "bot" }).ok, false);
  assert.equal(parseAgentListingBody({ ...body, agent: { ...body.agent, connection_type: "grpc" } }).ok, false);
  assert.equal(parseAgentListingBody({ ...body, agent: { ...body.agent, logo_url: "http://example.com/a.png" } }).ok, false);
  assert.equal(parseAgentListingBody({ ...body, agent: { ...body.agent, name: 5 } }).ok, false);
  assert.equal(parseAgentListingBody({ ...body, visibility: "hidden" }).ok, false);
  assert.equal(parseAgentListingBody({ listing_type: "agent", visibility: "public" }).ok, false);
});

test("failures are explained and a plain endpoint response is not treated as a saved agent", () => {
  assert.equal(confirmsAgentListing({ listing_type: "agent" }), true);
  assert.equal(confirmsAgentListing({ id: "e1", slug: "x" }), false);
  const legacy = extractErrorMessage(JSON.stringify({ detail: [
    { type: "extra_forbidden", loc: ["body", "listing_type"], msg: "Extra inputs are not permitted" },
    { type: "extra_forbidden", loc: ["body", "agent"], msg: "Extra inputs are not permitted" },
    { type: "missing", loc: ["body", "name"], msg: "Field required" },
    { type: "missing", loc: ["body", "upstream_url"], msg: "Field required" },
  ] }), 422);
  assert.equal(mapAgentListingFailure(422, undefined, legacy).kind, "unsupported");
  assert.equal(mapAgentListingFailure(422, "agent_listing_unsupported", "").kind, "unsupported");
  assert.match(mapAgentListingFailure(422, undefined, "Field required").message, /Nothing was saved/);
  assert.equal(mapAgentListingFailure(401, undefined, "").kind, "signed_out");
  assert.equal(mapAgentListingFailure(500, undefined, "boom").kind, "other");
});

test("agent listing copy has no dashes in prose and no Beta label", () => {
  for (const f of ["../components/seller-agent-listing-form.tsx", "./seller-agent-listing.ts"]) {
    const src = readFileSync(new URL(f, import.meta.url), "utf8");
    const strings = src.match(/"[^"\n]*"|'[^'\n]*'|>[^<>{}\n]+</g) ?? [];
    for (const s of strings) {
      if (/className|accent-|border-|bg-|text-|rounded|grid|flex|h-\d/.test(s)) continue;
      assert.doesNotMatch(s, /[a-z] [-\u2013\u2014] [a-z]|\u2014|\u2013/i, f + ": " + s);
      assert.doesNotMatch(s, /\bBeta\b/, f + ": " + s);
    }
  }
});

test("create payload always sends the chosen visibility", () => {
  for (const visibility of ["public", "private"]) {
    const body = buildAgentListingPayload({ ...good(), visibility });
    assert.equal(body.visibility, visibility);
    const parsed = parseAgentListingBody(body);
    assert.equal(parsed.ok, true);
    assert.equal(parsed.payload.visibility, visibility);
  }
  const missing = buildAgentListingPayload(good());
  delete missing.visibility;
  assert.equal(parseAgentListingBody(missing).ok, false);
  assert.equal(parseAgentListingBody({ ...missing, visibility: null }).ok, false);
});

test("agent categories include the directory categories and reject unknown ones", () => {
  for (const category of ["data", "ai", "finance", "weather", "geo", "media", "search", "dev-tools", "other", "kaspa", "market-data", "web-tools", "network-security", "utilities"]) {
    assert.ok(AGENT_CATEGORIES.includes(category), category);
    assert.equal(validateAgentListing({ ...good(), category }).category, undefined, category);
    const body = buildAgentListingPayload({ ...good(), category });
    assert.equal(parseAgentListingBody(body).ok, true, category);
  }
  assert.ok(validateAgentListing({ ...good(), category: "unknown" }).category);
  const body = buildAgentListingPayload({ ...good(), category: "unknown" });
  assert.equal(parseAgentListingBody(body).ok, false);
  assert.ok(validateAgentListing({ ...good(), logoUrl: "https://example.com/a.png#part" }).logoUrl);
});

test("an agent without an upstream URL is a profile only with no price", () => {
  const draft = { ...good(), upstreamUrl: "  ", priceCurrency: "KAS", price: "2" };
  assert.deepEqual(validateAgentListing(draft), {});
  const body = buildAgentListingPayload(draft);
  for (const key of ["upstream_url", "allowed_methods", "price_currency", "price_sompi", "price_usd_micros"]) assert.equal(key in body, false, key);
  assert.deepEqual(parseAgentListingBody(body), { ok: true, payload: body });
  assert.equal(parseAgentListingBody({ ...body, price_currency: "KAS", price_sompi: "100000000" }).ok, false);
});

test("agents with an upstream URL send an optional price and otherwise leave the default", () => {
  const draft = { ...good(), upstreamUrl: " https://api.example.com/agent ", priceCurrency: "KAS", price: "" };
  const def = buildAgentListingPayload(draft);
  assert.equal(def.upstream_url, "https://api.example.com/agent");
  assert.deepEqual(def.allowed_methods, ["GET", "POST"]);
  assert.equal("price_sompi" in def, false);
  assert.equal("price_currency" in def, false);
  assert.deepEqual(parseAgentListingBody(def), { ok: true, payload: def });
  assert.deepEqual(buildAgentListingPayload({ ...draft, connectionType: "rest" }).allowed_methods, ["GET"]);
  assert.deepEqual(buildAgentListingPayload({ ...draft, connectionType: "webhook" }).allowed_methods, ["POST"]);
  assert.deepEqual(buildAgentListingPayload({ ...draft, connectionType: "a2a" }).allowed_methods, ["POST"]);

  const kas = buildAgentListingPayload({ ...draft, price: "1.5" });
  assert.equal(kas.price_currency, "KAS");
  assert.equal(kas.price_sompi, "150000000");
  assert.deepEqual(parseAgentListingBody(kas), { ok: true, payload: kas });
  assert.equal(JSON.parse(stringifyWithIntegers(kas, ["price_sompi", "price_usd_micros"])).price_sompi, 150000000);

  const usd = buildAgentListingPayload({ ...draft, priceCurrency: "USD", price: "0.10" });
  assert.equal(usd.price_currency, "USD");
  assert.equal(usd.price_usd_micros, "100000");
  assert.deepEqual(parseAgentListingBody(usd), { ok: true, payload: usd });

  assert.ok(validateAgentListing({ ...draft, price: "0" }).price);
  assert.ok(validateAgentListing({ ...draft, priceCurrency: "USD", price: "abc" }).price);
  assert.ok(validateAgentListing({ ...draft, upstreamUrl: "http://api.example.com/agent" }).upstreamUrl);
  assert.equal(validateAgentListing({ ...draft, upstreamUrl: "http://api.example.com/agent", visibility: "private" }).upstreamUrl, undefined);
  assert.ok(validateAgentListing({ ...draft, upstreamUrl: "https://localhost/agent" }).upstreamUrl);
  assert.equal(parseAgentListingBody({ ...def, upstream_url: 5 }).ok, false);
  assert.equal(parseAgentListingBody({ ...kas, price_usd_micros: "100000" }).ok, false);
  assert.equal(parseAgentListingBody({ ...def, price_currency: "USD" }).ok, false);
  assert.equal(parseAgentListingBody({ ...def, allowed_methods: ["TRACE"] }).ok, false);
});

test("gateway validation and payout errors are shown as such", () => {
  const v = mapAgentListingFailure(422, undefined, "agent.logo_url: logo_url must not contain a fragment; agent.category: Input should be 'data'");
  assert.equal(v.kind, "validation");
  assert.equal(v.title, "Check your agent listing");
  assert.match(v.message, /Logo URL: Must not contain a fragment/);
  assert.match(v.message, /Category: Input should be/);
  for (const [status, text] of [
    [422, "agent.connection_type: Input should be 'rest', 'webhook', 'mcp' or 'a2a'"],
    [422, "agent.name: Field required"],
    [422, "upstream_url did not answer the reachability check"],
    [422, "visibility and is_public_listed conflict"],
    [422, "listing_type cannot be changed after creation"],
    [422, "agent.extra: Extra inputs are not permitted"],
    [403, "public directory listing is admin-approved only on this network"],
    [404, "Not Found"],
  ]) {
    assert.notEqual(mapAgentListingFailure(status, undefined, text).kind, "unsupported", text);
  }
  assert.equal(mapAgentListingFailure(422, "invalid_request", "listing_type: Extra inputs are not permitted").kind, "validation");
  const payout = mapAgentListingFailure(409, "kaspa_payout_required", "a Kaspa payout address is required");
  assert.equal(payout.kind, "payout_required");
  assert.match(payout.message, /Kaspa payout address/);
});

test("agent updates forward partial changes and preserve clearing", () => {
  assert.deepEqual(splitAgentUpdate({ agent: { framework: null, logo_url: null, category: null, description: null }, visibility: "private" }), {
    ok: true,
    agent: { agent: { framework: null, logo_url: null, category: null, description: null }, visibility: "private" },
    rest: {},
  });
  assert.deepEqual(splitAgentUpdate({ visibility: "public", price_currency: "KAS", price_sompi: "100000000" }).rest, { price_currency: "KAS", price_sompi: "100000000" });
  assert.equal(splitAgentUpdate({ agent: { name: null } }).ok, false);
  assert.equal(splitAgentUpdate({ agent: { connection_type: null } }).ok, false);
  assert.equal(splitAgentUpdate({ agent: null }).ok, false);
  assert.equal(splitAgentUpdate({ visibility: null }).ok, false);
  assert.equal(splitAgentUpdate({ agent: {}, visibility: "public", is_public_listed: false }).ok, false);
  assert.equal(splitAgentUpdate({ listing_type: "unknown" }).ok, false);
});

test("public directory hides private agents and marks agent listings", () => {
  const entries = [
    { slug: "old-api" },
    { slug: "api", listing_type: "api" },
    { slug: "agent", listing_type: "agent", visibility: "public" },
    { slug: "secret", listing_type: "agent", visibility: "private" },
  ];
  assert.deepEqual(publicDirectoryEntries(entries).map((e) => e.slug), ["old-api", "api", "agent"]);
  const page = readFileSync(new URL("../app/directory/page.tsx", import.meta.url), "utf8");
  assert.match(page, /publicDirectoryEntries\(result\.data\.endpoints\)/);
  const explorer = readFileSync(new URL("../components/directory-explorer.tsx", import.meta.url), "utf8");
  assert.match(explorer, /e\.listing_type === "agent" \? \([\s\S]*?data-directory-agent-badge=""[^>]*>Agent</);
  assert.match(explorer, /e\.visibility === "private"\) return false/);
});

test("agent listings use the existing session proxy and gateway methods", () => {
  const form = readFileSync(new URL("../components/seller-agent-listing-form.tsx", import.meta.url), "utf8");
  assert.match(form, /apiFetch<unknown>\("\/api\/endpoints", \{ method: "POST", body: buildAgentListingPayload\(draft\) \}\)/);
  const create = readFileSync(new URL("../app/api/endpoints/route.ts", import.meta.url), "utf8");
  assert.match(create, /gatewayRequest<unknown>\("\/v1\/endpoints", \{\s*method: "POST",\s*bearer: auth\.token/);
  const update = readFileSync(new URL("../app/api/endpoints/[id]/route.ts", import.meta.url), "utf8");
  assert.match(update, /splitAgentUpdate\(body\)/);
  assert.match(update, /method: "PATCH"/);
});
