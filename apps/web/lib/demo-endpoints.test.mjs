import assert from "node:assert/strict";
import { test } from "node:test";
import { DEMO_ENDPOINT_SLUGS, isDemoEndpoint } from "./demo-endpoints.ts";

test("only the four KasGate demo slugs are labelled Demo", () => {
  assert.equal(DEMO_ENDPOINT_SLUGS.size, 4);
  for (const slug of ["demo-httpbin", "kas-price", "kaspa-network", "kaspa-address"]) assert.equal(isDemoEndpoint(slug), true);
  for (const slug of ["weather-api-1a2b3c", "kaspa-node-tn10-abc123", "Demo-httpbin", "demo-httpbin ", ""]) assert.equal(isDemoEndpoint(slug), false);
});
