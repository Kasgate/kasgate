import assert from "node:assert/strict";
import { test } from "node:test";
import { DEMO_ENDPOINT_SLUGS, isDemoEndpoint } from "./demo-endpoints.ts";

const DEMO_PAY_TO = "kaspatest:qpp4pfqlztd9phu9smstamuydskst3ahdah7gdl70jqnfpn5glf36wp0u4dzn";
const OTHER_PAY_TO = "kaspatest:qz0c8gf8lm54u4m3dw6p0z23vhfmryj8x7qxmq9k5v0ufluhlqqxqvsk3l4ka";

test("only the four KasGate demo slugs paying to the demo merchant are labelled Demo", () => {
  assert.equal(DEMO_ENDPOINT_SLUGS.size, 4);
  for (const slug of ["demo-httpbin", "kas-price", "kaspa-network", "kaspa-address"]) {
    assert.equal(isDemoEndpoint({ slug, pay_to: DEMO_PAY_TO }), true);
    assert.equal(isDemoEndpoint({ slug, pay_to: OTHER_PAY_TO }), false);
  }
  for (const slug of ["weather-api-1a2b3c", "Demo-httpbin", "demo-httpbin ", ""]) assert.equal(isDemoEndpoint({ slug, pay_to: DEMO_PAY_TO }), false);
});
