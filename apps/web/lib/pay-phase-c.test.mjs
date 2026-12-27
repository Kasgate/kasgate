import assert from "node:assert/strict";
import test from "node:test";
import {
  checkOfframpConfigBody,
  checkOnrampRequestBody,
  isOnrampEligible,
  isSafeHttpsUrl,
  normalizeOfframpConfig,
  parseOnrampResponse,
  parseSafeHttpsUrl,
  sanitizeOfframpPartnerLinks,
} from "./pay-phase-c.ts";

test("isSafeHttpsUrl accepts public https URLs", () => {
  for (const url of [
    "https://example.com",
    "https://pay.example.com/widget?session=abc&x=1",
    "https://example.com:8443/path#frag",
    "https://8.8.8.8/widget",
    "https://xn--r8jz45g.jp/",
    "HTTPS://Example.COM/Widget",
  ]) {
    assert.equal(isSafeHttpsUrl(url), true, url);
    assert.ok(parseSafeHttpsUrl(url) instanceof URL, url);
  }
});

test("isSafeHttpsUrl rejects non-https schemes, relative URLs and non-strings", () => {
  for (const url of [
    "javascript:alert(1)",
    "javascript:https://example.com",
    "data:text/html,<script>alert(1)<\/script>",
    "http://example.com",
    "file:///etc/passwd",
    "ftp://example.com",
    "//example.com/widget",
    "/relative/path",
    "example.com",
    "https:example.com",
    "https:/example.com",
    "",
    null,
    undefined,
    42,
    { href: "https://example.com" },
  ]) {
    assert.equal(isSafeHttpsUrl(url), false, String(url));
  }
});

test("isSafeHttpsUrl rejects whitespace and control characters", () => {
  for (const url of [
    " https://example.com",
    "https://example.com ",
    "https://example.com\n",
    "\nhttps://example.com",
    "https://exa mple.com",
    "https://example.com/\u0000",
    "https://example.com\\@evil.com",
    "https://example.com/\tx",
  ]) {
    assert.equal(isSafeHttpsUrl(url), false, JSON.stringify(url));
  }
});

test("isSafeHttpsUrl rejects credentials in the URL", () => {
  assert.equal(isSafeHttpsUrl("https://user:pass@example.com"), false);
  assert.equal(isSafeHttpsUrl("https://user@example.com"), false);
  assert.equal(isSafeHttpsUrl("https://:pass@example.com"), false);
});

test("isSafeHttpsUrl rejects local, loopback, private, link-local and CGNAT hosts", () => {
  for (const url of [
    "https://localhost",
    "https://localhost:3000/",
    "https://localhost./",
    "https://LOCALHOST/",
    "https://foo.localhost/",
    "https://127.0.0.1",
    "https://127.1.2.3/",
    "https://0.0.0.0/",
    "https://[::1]",
    "https://[::1]/widget",
    "https://[0:0:0:0:0:0:0:1]/",
    "https://[::]/",
    "https://[::ffff:127.0.0.1]/",
    "https://[::ffff:7f00:1]/",
    "https://[::ffff:10.0.0.1]/",
    "https://10.0.0.1",
    "https://172.16.0.1",
    "https://172.31.255.255/",
    "https://192.168.1.1",
    "https://169.254.169.254",
    "https://100.64.0.1/",
    "https://100.127.255.255/",
    "https://[fe80::1]/",
    "https://[febf::1]/",
    "https://[fc00::1]/",
    "https://[fd12:3456::1]/",
    "https://foo.local",
    "https://foo.internal",
    "https://service.internal/path",
  ]) {
    assert.equal(isSafeHttpsUrl(url), false, url);
  }
  // Public neighbours of private ranges stay allowed.
  for (const url of ["https://172.15.0.1/", "https://172.32.0.1/", "https://100.63.0.1/", "https://100.128.0.1/", "https://[2606:4700::1111]/"]) {
    assert.equal(isSafeHttpsUrl(url), true, url);
  }
});

test("isSafeHttpsUrl rejects bare numeric, hex and octal IPs and dotless hosts", () => {
  for (const url of [
    "https://2130706433/",
    "https://0x7f000001/",
    "https://0177.0.0.1/",
    "https://127.1/",
    "https://intranet/",
    "https://gateway/",
    "https://12345/",
  ]) {
    assert.equal(isSafeHttpsUrl(url), false, url);
  }
});

test("checkOfframpConfigBody accepts a valid full config and normalises blanks", () => {
  const ok = checkOfframpConfigBody({
    enabled: true,
    webhook_url: "https://hooks.partner.example/kasgate",
    min_usd: "25.50",
    auto_trigger_events: ["payment.confirmed", "settlement.completed"],
    partner_id: "partner-one",
  });
  assert.equal(ok.ok, true);
  if (ok.ok) {
    assert.deepEqual(ok.value, {
      enabled: true,
      webhook_url: "https://hooks.partner.example/kasgate",
      min_usd: "25.50",
      auto_trigger_events: ["payment.confirmed", "settlement.completed"],
      partner_id: "partner-one",
    });
  }
  const disabled = checkOfframpConfigBody({ enabled: false, webhook_url: "", min_usd: null });
  assert.equal(disabled.ok, true);
  if (disabled.ok) assert.equal(disabled.value.webhook_url, null);
  const nullUrl = checkOfframpConfigBody({ enabled: false, webhook_url: null });
  assert.equal(nullUrl.ok, true);
});

test("checkOfframpConfigBody rejects unknown keys and non-objects", () => {
  assert.equal(checkOfframpConfigBody({ enabled: false, merchant_id: "m1" }).ok, false);
  assert.equal(checkOfframpConfigBody({ secret: "x" }).ok, false);
  assert.equal(checkOfframpConfigBody([]).ok, false);
  assert.equal(checkOfframpConfigBody(null).ok, false);
  assert.equal(checkOfframpConfigBody("enabled=true").ok, false);
});

test("checkOfframpConfigBody rejects non-https or private webhook URLs", () => {
  for (const url of [
    "http://hooks.example.com/x",
    "javascript:alert(1)",
    "https://localhost/hook",
    "https://127.0.0.1/hook",
    "https://10.1.2.3/hook",
    "https://192.168.0.10/hook",
    "https://169.254.169.254/hook",
    "https://user:pw@hooks.example.com/x",
    "https://intranet/hook",
    123,
  ]) {
    assert.equal(checkOfframpConfigBody({ enabled: false, webhook_url: url }).ok, false, String(url));
  }
});

test("checkOfframpConfigBody requires a valid webhook_url when enabled", () => {
  assert.equal(checkOfframpConfigBody({ enabled: true }).ok, false);
  assert.equal(checkOfframpConfigBody({ enabled: true, webhook_url: null }).ok, false);
  assert.equal(checkOfframpConfigBody({ enabled: true, webhook_url: "" }).ok, false);
  assert.equal(checkOfframpConfigBody({ enabled: true, webhook_url: "https://hooks.example.com/x" }).ok, true);
  assert.equal(checkOfframpConfigBody({ enabled: "true" }).ok, false);
});

test("checkOfframpConfigBody validates min_usd decimals", () => {
  for (const v of ["0", "0.00", "12.5", "12.50", "1000000", "999999.99"]) {
    assert.equal(checkOfframpConfigBody({ min_usd: v }).ok, true, v);
  }
  for (const v of ["12a50", "-1", "-0.5", "1000000.01", "1000001", "1.234", "1e3", ".5", " 5", 12.5, "12345678"]) {
    assert.equal(checkOfframpConfigBody({ min_usd: v }).ok, false, String(v));
  }
});

test("checkOfframpConfigBody validates auto_trigger_events subset and uniqueness", () => {
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: [] }).ok, true);
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: ["settlement.completed"] }).ok, true);
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: ["payment.confirmed", "payment.failed"] }).ok, false);
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: ["PAYMENT.CONFIRMED"] }).ok, false);
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: ["payment.confirmed", "payment.confirmed"] }).ok, false);
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: "payment.confirmed" }).ok, false);
  assert.equal(checkOfframpConfigBody({ auto_trigger_events: [1] }).ok, false);
});

test("checkOfframpConfigBody validates optional partner_id slug", () => {
  assert.equal(checkOfframpConfigBody({ partner_id: "acme" }).ok, true);
  assert.equal(checkOfframpConfigBody({ partner_id: null }).ok, true);
  assert.equal(checkOfframpConfigBody({ partner_id: "Acme Partner!" }).ok, false);
  assert.equal(checkOfframpConfigBody({ partner_id: "../x" }).ok, false);
});

test("isOnrampEligible is true for single-output native KAS awaiting payment", () => {
  assert.equal(isOnrampEligible({ session_id: "s", display_state: "ready_to_pay", settlement_asset: "KAS", quoted_sompi: "1000" }), true);
  assert.equal(isOnrampEligible({ session_id: "s", settlement_asset: "KAS" }, "ready_to_pay"), true);
  assert.equal(isOnrampEligible({ session_id: "s", status: "awaiting_payment" }), true);
  assert.equal(isOnrampEligible({ session_id: "s", display_state: "ready_to_pay", stablecoin_settlement: null }), true);
});

test("isOnrampEligible is false for stablecoin and multi-output sessions", () => {
  assert.equal(isOnrampEligible({ display_state: "ready_to_pay", settlement_asset: "USDC" }), false);
  assert.equal(isOnrampEligible({ display_state: "ready_to_pay", settlement_asset: "USDT" }), false);
  assert.equal(
    isOnrampEligible({
      display_state: "ready_to_pay",
      settlement_asset: "KAS",
      stablecoin_settlement: { outputs: [{ role: "swap_deposit", address: "kaspa:q", amount_sompi: "1" }] },
    }),
    false,
  );
  assert.equal(
    isOnrampEligible({
      display_state: "ready_to_pay",
      outputs: [
        { address: "kaspa:a", amount_sompi: "1" },
        { address: "kaspa:b", amount_sompi: "2" },
      ],
    }),
    false,
  );
});

test("isOnrampEligible is false outside awaiting payment", () => {
  for (const state of ["payment_detected", "confirmed", "quote_expired", "underpaid", "failed", "refunded"]) {
    assert.equal(isOnrampEligible({ display_state: state, settlement_asset: "KAS" }), false, state);
    assert.equal(isOnrampEligible({ display_state: "ready_to_pay", settlement_asset: "KAS" }, state), false, "resolved " + state);
  }
  assert.equal(isOnrampEligible({ display_state: "ready_to_pay", status: "payment_detected" }), false);
  assert.equal(isOnrampEligible({ status: "confirmed" }), false);
  assert.equal(isOnrampEligible(null), false);
  assert.equal(isOnrampEligible(undefined), false);
});

test("parseOnrampResponse enables only with a safe https widget_url", () => {
  assert.deepEqual(parseOnrampResponse({ enabled: true, widget_url: "https://widget.example.com/buy?x=1" }), {
    enabled: true,
    widget_url: "https://widget.example.com/buy?x=1",
  });
  assert.deepEqual(parseOnrampResponse({ enabled: false, reason: "onramp_not_configured" }), {
    enabled: false,
    reason: "onramp_not_configured",
  });
  assert.deepEqual(parseOnrampResponse({ enabled: false }), { enabled: false, reason: "onramp_disabled" });
  for (const widget of ["javascript:alert(1)", "http://widget.example.com", "https://localhost/x", "https://10.0.0.1/x", "", undefined, 5]) {
    assert.deepEqual(parseOnrampResponse({ enabled: true, widget_url: widget }), { enabled: false, reason: "invalid_widget_url" }, String(widget));
  }
  assert.equal(parseOnrampResponse(null).enabled, false);
  assert.equal(parseOnrampResponse([{ enabled: true, widget_url: "https://example.com" }]).enabled, false);
  assert.equal(parseOnrampResponse({ enabled: "true", widget_url: "https://example.com" }).enabled, false);
});

test("checkOnrampRequestBody accepts only empty objects", () => {
  assert.equal(checkOnrampRequestBody({}).ok, true);
  assert.equal(checkOnrampRequestBody({ amount: "1" }).ok, false);
  assert.equal(checkOnrampRequestBody([]).ok, false);
  assert.equal(checkOnrampRequestBody(null).ok, false);
});

test("sanitizeOfframpPartnerLinks keeps safe https links and drops unsafe ones", () => {
  const links = sanitizeOfframpPartnerLinks([
    { id: "a", name: "Partner A", url: "https://partner-a.example/kasgate" },
    { id: "b", name: "Bad scheme", url: "javascript:alert(1)" },
    { id: "c", name: "Plain http", url: "http://partner-c.example" },
    { id: "d", name: "Private", url: "https://192.168.1.5/" },
    { id: "e", name: "Creds", deep_link: "https://u:p@partner-e.example/" },
    { id: "f", name: "Partner F", deep_link: "https://partner-f.example/start" },
    "https://partner-g.example",
    null,
  ]);
  assert.deepEqual(
    links.map((l) => [l.id, l.url]),
    [
      ["a", "https://partner-a.example/kasgate"],
      ["f", "https://partner-f.example/start"],
    ],
  );
  assert.deepEqual(sanitizeOfframpPartnerLinks({ partners: [{ url: "https://p.example" }] }).map((l) => l.url), ["https://p.example"]);
  assert.deepEqual(sanitizeOfframpPartnerLinks(undefined), []);
});

test("normalizeOfframpConfig sanitises partner links and handles unavailable", () => {
  const view = normalizeOfframpConfig({
    enabled: true,
    webhook_url: "https://hooks.example.com/x",
    min_usd: "10",
    auto_trigger_events: ["payment.confirmed", "bogus"],
    partners: [{ name: "Ok", url: "https://ok.example" }, { name: "Bad", url: "javascript:alert(1)" }],
  });
  assert.equal(view.available, true);
  assert.equal(view.enabled, true);
  assert.deepEqual(view.auto_trigger_events, ["payment.confirmed"]);
  assert.deepEqual(view.partners.map((p) => p.url), ["https://ok.example"]);
  const unsafeStored = normalizeOfframpConfig({ enabled: false, webhook_url: "https://localhost/x" });
  assert.equal(unsafeStored.webhook_url, "");
  const off = normalizeOfframpConfig({ available: false });
  assert.equal(off.available, false);
  assert.equal(off.reason, "offramp_not_configured");
});

// ---- Hosted fiat redirect routes (/go/buy-kas, /go/sell-kas) ------------------------------------------------------

import { buildFiatRedirectResponse, isFiatBuyEnabled, isFiatSellEnabled } from "./server/fiat-redirect.ts";
import {
  buildBuyKasWithCardHref,
  BUY_KAS_WITH_CARD_PATH,
  CASH_OUT_KAS_PATH,
  validateFiatRedirectAmount,
} from "./pay-phase-c.ts";

function assertNotFound(res) {
  assert.equal(res.status, 404);
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("location"), null);
}

test("fiat redirect: unset or empty env value returns 404 with no-store", () => {
  for (const v of [undefined, "", "   ", "\t\n"]) assertNotFound(buildFiatRedirectResponse(v));
});

test("fiat redirect: unsafe targets return 404", () => {
  for (const v of [
    "http://example.com/buy",
    "javascript:alert(1)",
    "data:text/html,hi",
    "//example.com/buy",
    "/pay",
    "https://127.0.0.1/x",
    "https://localhost/x",
    "https://10.0.0.1/x",
    "https://192.168.1.5/x",
    "https://[::1]/x",
    "https://user:pass@example.com/x",
    "https://example.com/a b",
  ]) {
    assertNotFound(buildFiatRedirectResponse(v));
  }
});

test("fiat redirect: valid public https target returns 302 with no-store and no-referrer", () => {
  const res = buildFiatRedirectResponse("  https://example.com/buy  ");
  assert.equal(res.status, 302);
  assert.equal(res.headers.get("location"), "https://example.com/buy");
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("referrer-policy"), "no-referrer");
});

test("fiat redirect: never appends request query parameters", async () => {
  const { GET: buyGet } = await import("../app/go/buy-kas/route.ts");
  const { GET: sellGet } = await import("../app/go/sell-kas/route.ts");
  const prevBuy = process.env.FIAT_ONRAMP_URL;
  const prevSell = process.env.FIAT_OFFRAMP_URL;
  try {
    process.env.FIAT_ONRAMP_URL = "https://example.com/buy";
    process.env.FIAT_OFFRAMP_URL = "https://example.org/sell?x=1";
    const buy = buyGet(new Request("https://kasgate.app/go/buy-kas"));
    assert.equal(buy.status, 302);
    assert.equal(buy.headers.get("location"), "https://example.com/buy");
    const sell = sellGet();
    assert.equal(sell.status, 302);
    assert.equal(sell.headers.get("location"), "https://example.org/sell?x=1");
    assert.equal(sell.headers.get("referrer-policy"), "no-referrer");
    delete process.env.FIAT_ONRAMP_URL;
    delete process.env.FIAT_OFFRAMP_URL;
    assertNotFound(buyGet(new Request("https://kasgate.app/go/buy-kas")));
    assertNotFound(sellGet());
  } finally {
    if (prevBuy === undefined) delete process.env.FIAT_ONRAMP_URL;
    else process.env.FIAT_ONRAMP_URL = prevBuy;
    if (prevSell === undefined) delete process.env.FIAT_OFFRAMP_URL;
    else process.env.FIAT_OFFRAMP_URL = prevSell;
  }
});

test("fiat enabled flags are booleans that follow the env vars", () => {
  const prevBuy = process.env.FIAT_ONRAMP_URL;
  const prevSell = process.env.FIAT_OFFRAMP_URL;
  try {
    delete process.env.FIAT_ONRAMP_URL;
    delete process.env.FIAT_OFFRAMP_URL;
    assert.equal(isFiatBuyEnabled(), false);
    assert.equal(isFiatSellEnabled(), false);
    process.env.FIAT_ONRAMP_URL = " https://example.com/buy ";
    process.env.FIAT_OFFRAMP_URL = "http://example.com/sell";
    assert.equal(isFiatBuyEnabled(), true);
    assert.equal(isFiatSellEnabled(), false);
    process.env.FIAT_ONRAMP_URL = "https://user:pass@example.com/buy";
    process.env.FIAT_OFFRAMP_URL = "https://example.org/sell";
    assert.equal(isFiatBuyEnabled(), false);
    assert.equal(isFiatSellEnabled(), true);
  } finally {
    if (prevBuy === undefined) delete process.env.FIAT_ONRAMP_URL;
    else process.env.FIAT_ONRAMP_URL = prevBuy;
    if (prevSell === undefined) delete process.env.FIAT_OFFRAMP_URL;
    else process.env.FIAT_OFFRAMP_URL = prevSell;
  }
});

test("fiat link paths are same-origin redirect routes, not external URLs", () => {
  assert.equal(BUY_KAS_WITH_CARD_PATH, "/go/buy-kas");
  assert.equal(CASH_OUT_KAS_PATH, "/go/sell-kas");
});


test("validateFiatRedirectAmount and buildBuyKasWithCardHref enforce strict USD allowlist (1..25000, max 2 decimals)", () => {
  for (const [input, expected] of [
    ["1", "1"],
    ["1.00", "1.00"],
    ["19.99", "19.99"],
    ["25000", "25000"],
    ["25000.00", "25000.00"],
    [" 42.5 ", "42.5"],
    [100, "100"],
  ]) {
    assert.equal(validateFiatRedirectAmount(input), expected);
  }

  for (const invalid of [
    undefined,
    null,
    "",
    "   ",
    "0",
    "0.99",
    "0.5",
    "-5",
    "25000.01",
    "25001",
    "10.123",
    "1e3",
    "abc",
    "NaN",
    "Infinity",
    "https://evil.com",
    "10\r\nLocation: https://evil.com",
    "10&redirect=https://evil.com",
    NaN,
    Infinity,
  ]) {
    assert.equal(validateFiatRedirectAmount(invalid), null, "should reject " + String(invalid));
  }

  assert.equal(buildBuyKasWithCardHref("19.99"), "/go/buy-kas?amount=19.99");
  assert.equal(buildBuyKasWithCardHref("0.50"), "/go/buy-kas");
  assert.equal(buildBuyKasWithCardHref("https://evil.com"), "/go/buy-kas");
  assert.equal(buildBuyKasWithCardHref(undefined), "/go/buy-kas");
});

test("fiat redirect /go/buy-kas allows only validated amount, never overrides server params, and blocks open redirects", async () => {
  const { GET: buyGet } = await import("../app/go/buy-kas/route.ts");
  const prevBuy = process.env.FIAT_ONRAMP_URL;
  try {
    process.env.FIAT_ONRAMP_URL = "https://example.com/buy?from=usd&to=kas";

    // Valid amount appended alongside server params
    const okRes = buyGet(new Request("https://kasgate.app/go/buy-kas?amount=19.99"));
    assert.equal(okRes.status, 302);
    assert.equal(okRes.headers.get("location"), "https://example.com/buy?from=usd&to=kas&amount=19.99");

    // Boundary values accepted
    const minRes = buyGet(new Request("https://kasgate.app/go/buy-kas?amount=1"));
    assert.equal(minRes.headers.get("location"), "https://example.com/buy?from=usd&to=kas&amount=1");
    const maxRes = buyGet(new Request("https://kasgate.app/go/buy-kas?amount=25000"));
    assert.equal(maxRes.headers.get("location"), "https://example.com/buy?from=usd&to=kas&amount=25000");

    // Arbitrary params and open redirect probes are ignored/dropped; server from/to untouched
    const probeRes = buyGet(
      new Request(
        "https://kasgate.app/go/buy-kas?amount=45.50&redirect=https://evil.com&url=https://evil.com&next=//evil.com&from=eur&to=btc&address=kaspa:qqqq",
      ),
    );
    assert.equal(probeRes.status, 302);
    assert.equal(probeRes.headers.get("location"), "https://example.com/buy?from=usd&to=kas&amount=45.50");

    // Invalid amount values fall back cleanly to base server URL
    for (const bad of ["0", "0.99", "25000.01", "10.123", "-5", "abc", "https://evil.com", "%0d%0a"]) {
      const res = buyGet(new Request("https://kasgate.app/go/buy-kas?amount=" + encodeURIComponent(bad)));
      assert.equal(res.status, 302);
      assert.equal(res.headers.get("location"), "https://example.com/buy?from=usd&to=kas");
    }

    // Never overrides an amount already configured on the server URL
    process.env.FIAT_ONRAMP_URL = "https://example.com/buy?from=usd&to=kas&amount=50";
    const fixedRes = buyGet(new Request("https://kasgate.app/go/buy-kas?amount=99"));
    assert.equal(fixedRes.headers.get("location"), "https://example.com/buy?from=usd&to=kas&amount=50");
  } finally {
    if (prevBuy === undefined) delete process.env.FIAT_ONRAMP_URL;
    else process.env.FIAT_ONRAMP_URL = prevBuy;
  }
});

test("PayLinkCheckout implements fiat first sheet, collapsible Payment details, and optional Don't have KAS yet? guide", async () => {
  const { readFileSync } = await import("node:fs");
  const checkout = readFileSync(new URL("../components/pay-v2-checkout.tsx", import.meta.url), "utf8");
  const docsPay = readFileSync(new URL("../app/docs/pay/page.tsx", import.meta.url), "utf8");

  assert.match(checkout, /data-testid="pay-fiat-hero"/);
  assert.match(checkout, /data-testid="pay-hero-merchant"/);
  assert.match(checkout, /data-testid="pay-hero-countdown"/);
  assert.match(checkout, /data-testid="payment-details-toggle"/);
  assert.match(checkout, /data-testid="payment-details-panel"/);
  assert.match(checkout, /data-testid="dont-have-kas-toggle"/);
  assert.match(checkout, /data-testid="dont-have-kas-panel"/);
  assert.match(checkout, /Copy payment address/);
  assert.match(checkout, /Copy exact KAS amount/);
  assert.match(checkout, /buildBuyKasWithCardHref\(/);
  assert.match(checkout, /non custodial fiat on ramp partner/);

  // Zero provider names in checkout and /docs/pay
  const partnerNames = /changenow|changelly|topper|guardarian|transak|moonpay|simplex/i;
  assert.doesNotMatch(checkout, partnerNames);
  assert.doesNotMatch(docsPay, partnerNames);

  // Updated /docs/pay reflects fiat first sheet, mobile handoff, plain address QR fallback, and optional card guide
  assert.match(docsPay, /fiat first sheet/);
  assert.match(docsPay, /Open in Kaspa wallet/);
  assert.match(docsPay, /plain address QR fallback/);
  assert.match(docsPay, /Don&apos;t have KAS yet\?/);
});


test("wallet handoff fallback hint and QR wallet format hint use exact dash-free copy", async () => {
  const {
    getWalletHandoffFallbackHint,
    QR_WALLET_FORMAT_HINT,
    WALLET_HANDOFF_MAINNET_HINT,
    WALLET_HANDOFF_TESTNET_HINT,
  } = await import("./pay-phase-c.ts");

  assert.equal(
    QR_WALLET_FORMAT_HINT,
    "Use Amount QR for Kaspa native wallets like Kaspium, or Plain address QR for Tangem, Ledger, and other wallets.",
  );
  assert.equal(
    getWalletHandoffFallbackHint("kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e?amount=10"),
    WALLET_HANDOFF_MAINNET_HINT,
  );
  assert.equal(
    getWalletHandoffFallbackHint("kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya?amount=10"),
    WALLET_HANDOFF_TESTNET_HINT,
  );
  assert.equal(getWalletHandoffFallbackHint("unknown", false), WALLET_HANDOFF_MAINNET_HINT);
  assert.equal(getWalletHandoffFallbackHint("unknown", true), WALLET_HANDOFF_TESTNET_HINT);

  for (const text of [QR_WALLET_FORMAT_HINT, WALLET_HANDOFF_MAINNET_HINT, WALLET_HANDOFF_TESTNET_HINT]) {
    assert.ok(!/[\u2014\u2013]/.test(text), "no em or en dashes: " + text);
    assert.ok(!/[A-Za-z]-[A-Za-z]/.test(text), "no prose hyphens: " + text);
    assert.ok(!/\b(Beta|V2)\b/i.test(text), "no Beta or V2: " + text);
    assert.ok(!/changenow|changelly|topper|guardarian|transak|moonpay|simplex/i.test(text), "no partner names: " + text);
  }
});

test("startWalletHandoffFallback fires after delay when visible and cancels on visibilitychange, pagehide, blur, or cleanup", async () => {
  const { startWalletHandoffFallback } = await import("./pay-phase-c.ts");

  function makeEnv() {
    const winListeners = new Map();
    const docListeners = new Map();
    let nextTimer = 1;
    const timers = new Map();
    const win = {
      setTimeout(fn) {
        const id = nextTimer++;
        timers.set(id, fn);
        return id;
      },
      clearTimeout(id) {
        timers.delete(id);
      },
      addEventListener(type, fn) {
        if (!winListeners.has(type)) winListeners.set(type, new Set());
        winListeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        winListeners.get(type)?.delete(fn);
      },
      emit(type) {
        for (const fn of [...(winListeners.get(type) ?? [])]) fn();
      },
      listenerCount(type) {
        return winListeners.get(type)?.size ?? 0;
      },
    };
    const doc = {
      visibilityState: "visible",
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, new Set());
        docListeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        docListeners.get(type)?.delete(fn);
      },
      emit(type) {
        for (const fn of [...(docListeners.get(type) ?? [])]) fn();
      },
      listenerCount(type) {
        return docListeners.get(type)?.size ?? 0;
      },
    };
    return { win, doc, timers };
  }

  // 1. Fires when page remains visible after delay and cleans up listeners
  {
    const { win, doc, timers } = makeEnv();
    let fired = 0;
    startWalletHandoffFallback(() => { fired += 1; }, { win, doc, delayMs: 1000 });
    assert.equal(timers.size, 1);
    for (const fn of [...timers.values()]) fn();
    assert.equal(fired, 1);
    assert.equal(doc.listenerCount("visibilitychange"), 0);
    assert.equal(win.listenerCount("pagehide"), 0);
    assert.equal(win.listenerCount("blur"), 0);
  }

  // 2. Cancels on visibilitychange -> hidden
  {
    const { win, doc, timers } = makeEnv();
    let fired = 0;
    startWalletHandoffFallback(() => { fired += 1; }, { win, doc });
    doc.visibilityState = "hidden";
    doc.emit("visibilitychange");
    assert.equal(timers.size, 0);
    assert.equal(fired, 0);
    assert.equal(doc.listenerCount("visibilitychange"), 0);
  }

  // 3. Cancels on pagehide
  {
    const { win, doc, timers } = makeEnv();
    let fired = 0;
    startWalletHandoffFallback(() => { fired += 1; }, { win, doc });
    win.emit("pagehide");
    assert.equal(timers.size, 0);
    assert.equal(fired, 0);
  }

  // 4. Cancels on blur
  {
    const { win, doc, timers } = makeEnv();
    let fired = 0;
    startWalletHandoffFallback(() => { fired += 1; }, { win, doc });
    win.emit("blur");
    assert.equal(timers.size, 0);
    assert.equal(fired, 0);
  }

  // 5. Explicit cleanup (unmount) cancels timer and removes listeners
  {
    const { win, doc, timers } = makeEnv();
    let fired = 0;
    const stop = startWalletHandoffFallback(() => { fired += 1; }, { win, doc });
    stop();
    assert.equal(timers.size, 0);
    assert.equal(doc.listenerCount("visibilitychange"), 0);
    assert.equal(win.listenerCount("pagehide"), 0);
    assert.equal(win.listenerCount("blur"), 0);
    assert.equal(fired, 0);
  }
});

test("openExternalWithFallback handles mobile in-app WebViews (GSA/, ; wv)) and popup-allowed / popup-blocked browsers", async () => {
  const { isInAppWebView, openExternalWithFallback } = await import("./pay-phase-c.ts");

  const webViewUAs = [
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) GSA/310.0.618815487 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/UQ1A; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/123.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 [FBAN/FBIOS;FBAV/450.0]",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Instagram 320.0.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Twitter for iPhone",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Line/14.0.0",
  ];
  for (const ua of webViewUAs) {
    assert.equal(isInAppWebView(ua), true, ua);
    let openCalls = 0;
    const assigned = [];
    const result = openExternalWithFallback("/go/buy-kas?amount=25", {
      navigator: { userAgent: ua },
      open: () => {
        openCalls += 1;
        return {};
      },
      location: { assign: (url) => assigned.push(url) },
    });
    assert.equal(result, "same-tab");
    assert.equal(openCalls, 0, "in-app WebView skips window.open");
    assert.deepEqual(assigned, ["/go/buy-kas?amount=25"]);
  }

  const normalUAs = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
  ];
  for (const ua of normalUAs) {
    assert.equal(isInAppWebView(ua), false, ua);

    // Popup allowed -> opens new tab without "noopener" in features (spec-compliant mock returns null if "noopener" is passed),
    // immediately severs popup.opener = null, and does NOT navigate the active invoice tab
    const opened = [];
    const assigned1 = [];
    let createdPopup = null;
    const r1 = openExternalWithFallback("/go/buy-kas?amount=50", {
      navigator: { userAgent: ua },
      open: (url, target, features) => {
        opened.push([url, target, features]);
        if (typeof features === "string" && /\bnoopener\b/i.test(features)) {
          return null;
        }
        createdPopup = { closed: false, opener: { sameOrigin: true } };
        return createdPopup;
      },
      location: { assign: (url) => assigned1.push(url) },
    });
    assert.equal(r1, "popup");
    assert.deepEqual(opened, [["/go/buy-kas?amount=50", "_blank", undefined]]);
    assert.ok(createdPopup !== null, "window.open returned a WindowProxy");
    assert.equal(createdPopup.opener, null, "popup.opener is severed immediately after open");
    assert.deepEqual(assigned1, [], "active invoice tab is not navigated when popup succeeds");

    // Popup blocked (returns null) -> falls back to same-tab location.assign
    const assigned2 = [];
    const r2 = openExternalWithFallback("/go/buy-kas?amount=50", {
      navigator: { userAgent: ua },
      open: () => null,
      location: { assign: (url) => assigned2.push(url) },
    });
    assert.equal(r2, "same-tab");
    assert.deepEqual(assigned2, ["/go/buy-kas?amount=50"]);
  }
});

test("mobile handoff, Testnet 10 faucet CTA, preview feedback, portal, and header layout fixes are wired", async () => {
  const { readFileSync } = await import("node:fs");
  const qrCard = readFileSync(new URL("../components/kaspa-qr-card.tsx", import.meta.url), "utf8");
  const checkout = readFileSync(new URL("../components/pay-v2-checkout.tsx", import.meta.url), "utf8");
  const modal = readFileSync(new URL("../components/checkout-preview-modal.tsx", import.meta.url), "utf8");
  const chrome = readFileSync(new URL("../components/site-chrome.tsx", import.meta.url), "utf8");

  // Shared QR card: wallet handoff fallback hint + QR wallet format hint
  assert.match(qrCard, /startWalletHandoffFallback/);
  assert.match(qrCard, /getWalletHandoffFallbackHint/);
  assert.match(qrCard, /data-testid="wallet-handoff-fallback-hint"/);
  assert.match(qrCard, /QR_WALLET_FORMAT_HINT/);
  assert.match(qrCard, /data-testid="qr-wallet-format-hint"/);

  // Live checkout: Testnet 10 faucet CTA + Mainnet note + openExternalWithFallback
  assert.match(checkout, /TESTNET_FAUCET_URL/);
  assert.match(checkout, /openExternalWithFallback/);
  assert.ok(checkout.includes("Get free Testnet KAS"));
  assert.ok(checkout.includes("On Mainnet, this opens our non custodial card on ramp with your exact USD amount prefilled."));

  // Preview modal: createPortal to document.body + interactive button with immediate preview feedback
  assert.match(modal, /createPortal\(/);
  assert.match(modal, /document\.body/);
  assert.match(modal, /<button[\s\S]*?type="button"[\s\S]*?data-preview-buy-kas-state="preview"/);
  assert.ok(!modal.includes('aria-disabled="true"'), "preview Buy KAS button must stay interactive");
  assert.ok(
    modal.includes("Preview mode only: live checkout opens the non custodial card on ramp with your USD total prefilled."),
  );

  // Header brand uses shrink-0 so KasGate never overlaps GateKeeper
  assert.match(chrome, /<Link href="\/" className="[^"]*shrink-0[^"]*whitespace-nowrap/);
});
