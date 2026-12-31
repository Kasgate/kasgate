import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  AGENT_DESCRIPTION_MAX,
  buildAgentListingPayload,
  confirmsAgentListing,
  mapAgentListingFailure,
  parseAgentListingBody,
  validateAgentListing,
} from "./seller-agent-listing.ts";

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
  assert.equal(parseAgentListingBody({ ...body, upstream_url: "https://x.example" }).ok, false);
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
  assert.equal(mapAgentListingFailure(422, undefined, "Extra inputs are not permitted").kind, "unsupported");
  assert.match(mapAgentListingFailure(422, undefined, "Field required").message, /nothing was saved/);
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
