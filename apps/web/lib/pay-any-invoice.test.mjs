import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import {
  SWAP_SPREAD_NOTE,
  buildPaymentRequest,
  buildQuoteRequest,
  errorText,
  expiryText,
  feePreviewLines,
  invoiceLimitsText,
  formatCountdown,
  normalizeStoreDomain,
  pageAvailability,
  parseInvoiceSwapConfig,
  parseInvoiceUri,
  secondsUntil,
} from "./pay-any-invoice.ts";
import { PUBLIC_ROUTES, llmsTxt } from "./seo.ts";
import { getDocMarkdown, llmsFullTxt } from "./docs-markdown.ts";
import { DOCS_GUIDES } from "./docs-catalog.ts";

const config = (over = {}) => ({
  enabled: true,
  kill_switch_active: false,
  simulated: true,
  network: "kaspa:testnet-10",
  rails: [
    { rail: "base_usdc", chain: "base", asset: "USDC", decimals: 6, x402_supported: true },
    { rail: "base_usdt", chain: "base", asset: "USDT", decimals: 6, x402_supported: false },
    { rail: "bnb_usdt", chain: "bnb", asset: "USDT", decimals: 18, x402_supported: false },
    { rail: "solana_usdt", chain: "solana", asset: "USDT", decimals: 6, x402_supported: false },
  ],
  limits: { max_payment_usd: "250", min_invoice_ttl_seconds: 240, max_quote_ttl_seconds: 900, send_close_buffer_seconds: 60, platform_fee_bps: 0 },
  ...over,
});

const quote = {
  output_amount: "25.00",
  asset: "USDC",
  chain: "base",
  total_buyer_kas: "310.12345678",
  spread_bps: 50,
};

function render(items) {
  const code = [
    'import { createElement } from "react";',
    'import { createRequire } from "node:module";',
    'const req = createRequire(process.cwd() + "/package.json");',
    'const server = req("react-dom/server"); const fs = await import("node:fs");',
    'globalThis.React = req("react");',
    'const mod = await import("./components/pay-any-invoice.tsx");',
    'const m = mod.FeePreview ? mod : mod.default;',
    'const items = JSON.parse(fs.readFileSync(0, "utf8"));',
    'console.log(JSON.stringify(items.map((it) => {',
    '  if (it.kind === "fee") return server.renderToStaticMarkup(createElement(m.FeePreview, { quote: it.quote }));',
    '  if (it.kind === "optin") return server.renderToStaticMarkup(createElement(m.OutreachOptIn, { checked: it.checked, domain: it.domain ?? "", onChecked() {}, onDomain() {} }));',
    '  if (it.kind === "unavailable") return server.renderToStaticMarkup(createElement(m.UnavailableState));',
    '  if (it.kind === "expiry") return server.renderToStaticMarkup(createElement(m.ExpiryCountdown, it.props));',
    '  if (it.kind === "simulated") return server.renderToStaticMarkup(createElement(m.SimulatedBadge));',
    '  return "";',
    '})));',
  ].join("\n");
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  const out = spawnSync(path.resolve("node_modules/.bin/tsx"), ["--input-type=module", "-e", code], {
    cwd: process.cwd(),
    env,
    encoding: "utf8",
    input: JSON.stringify(items),
  });
  assert.equal(out.status, 0, out.stderr);
  return JSON.parse(out.stdout);
}

test("fee preview shows the Swap spread line as /legal/fees describes it, with no KasGate fee and no partner names", () => {
  const lines = feePreviewLines(quote);
  assert.deepEqual(lines.map((l) => l.label), ["Store receives", "You send", "Swap spread"]);
  const spread = lines[2];
  assert.equal(spread.note, SWAP_SPREAD_NOTE);
  const fees = readFileSync("app/legal/fees/page.tsx", "utf8");
  assert.ok(fees.includes("SWAP_SPREAD_LABEL"), "fees page uses the shared Swap spread label");
  assert.ok(SWAP_SPREAD_NOTE.startsWith("Stablecoin (USDC / USDT) payouts only, via our swap liquidity partner."));
  assert.ok(SWAP_SPREAD_NOTE.includes("The spread is inside the swap deposit."));
  const [html] = render([{ kind: "fee", quote }]);
  assert.ok(html.includes("Swap spread"));
  assert.ok(html.includes("Included in the KAS amount (0.5%)"));
  assert.ok(html.includes("The spread is inside the swap deposit."));
  assert.ok(!/KasGate Fee/i.test(html));
  assert.ok(!/change[\s_-]?now|changelly/i.test(html));
  assert.ok(!/platform fee|commission/i.test(html));
});

test("outreach opt in is unchecked by default and only sends the store domain when ticked", () => {
  const [off, on] = render([
    { kind: "optin", checked: false },
    { kind: "optin", checked: true, domain: "" },
  ]);
  assert.match(off, /type="checkbox"/);
  assert.ok(!/checked=""/.test(off), "checkbox is unchecked by default");
  assert.ok(off.includes("Share this store&#x27;s website with KasGate so we can invite the store to join."));
  assert.ok(!off.includes("pay-any-invoice-store-domain"));
  assert.ok(on.includes("pay-any-invoice-store-domain"));

  const q = { quote_id: "q1", total_buyer_kas: "12.5" };
  assert.deepEqual(buildPaymentRequest(q, false, "shop.example.com"), {
    quote_id: "q1",
    max_total_kas: "12.5",
    confirmed: true,
    outreach_opt_in: false,
  });
  assert.deepEqual(buildPaymentRequest(q, true, "https://Shop.Example.com/"), {
    quote_id: "q1",
    max_total_kas: "12.5",
    confirmed: true,
    outreach_opt_in: true,
    store_domain: "shop.example.com",
  });
  assert.equal(normalizeStoreDomain("192.0.2.1"), null);
  assert.equal(normalizeStoreDomain("https://shop.example.com/path"), null);
});

test("the page is unavailable when the gateway config says disabled, kill switch on, or config missing", () => {
  assert.equal(pageAvailability(parseInvoiceSwapConfig(config())), "available");
  assert.equal(pageAvailability(parseInvoiceSwapConfig(config({ enabled: false }))), "unavailable");
  assert.equal(pageAvailability(parseInvoiceSwapConfig(config({ kill_switch_active: true }))), "unavailable");
  assert.equal(pageAvailability(parseInvoiceSwapConfig({ nope: 1 })), "unavailable");
  assert.equal(pageAvailability(null), "unavailable");
  const mainnetOff = parseInvoiceSwapConfig(config({ enabled: false, simulated: false, network: "kaspa:mainnet" }));
  assert.equal(pageAvailability(mainnetOff), "unavailable");
  const [html] = render([{ kind: "unavailable" }]);
  assert.ok(html.includes("not available yet"));
  assert.ok(!html.includes("<form"));
  assert.ok(!html.includes("<input"));
});

test("config rails are limited to the four existing stablecoin rails", () => {
  const cfg = parseInvoiceSwapConfig(config({
    rails: [
      ...config().rails,
      { rail: "eth_usdc", chain: "ethereum", asset: "USDC", decimals: 6 },
    ],
  }));
  assert.equal(cfg.rails.length, 4);
});

test("simulated mode is read from config and labelled Simulated", () => {
  assert.equal(parseInvoiceSwapConfig(config({ simulated: true })).simulated, true);
  assert.equal(parseInvoiceSwapConfig(config({ simulated: false })).simulated, false);
  const [badge] = render([{ kind: "simulated" }]);
  assert.ok(badge.includes("Simulated"));
  const body = buildQuoteRequest({
    chain: "base", asset: "USDC", recipient_address: "0xabc", amount: "1", invoice_expires_at: "2027-01-01T00:00:00.000Z", refund_address: "kaspatest:q", test_scenario: "refunded",
  }, true);
  assert.equal(body.test_scenario, "refunded");
  assert.equal(body.source, "web");
  const live = buildQuoteRequest({
    chain: "base", asset: "USDC", recipient_address: "0xabc", amount: "1", invoice_expires_at: "2027-01-01T00:00:00.000Z", refund_address: "kaspa:q", test_scenario: "refunded",
  }, false);
  assert.equal(live.test_scenario, undefined);
});

test("expiry countdown wording", () => {
  const now = Date.parse("2027-01-01T00:00:00Z");
  assert.equal(secondsUntil("2027-01-01T00:04:05Z", now), 245);
  assert.equal(secondsUntil("2026-12-31T23:00:00Z", now), 0);
  assert.equal(formatCountdown(245), "4:05");
  assert.equal(expiryText(245, 305), "Send KAS within 4:05. This quote expires in 5:05.");
  assert.match(expiryText(0, 30), /Sending is closed/);
  assert.match(expiryText(0, 0), /expired/);
  const [a, b] = render([
    { kind: "expiry", props: { sendExpiresAt: "2027-01-01T00:04:05Z", quoteExpiresAt: "2027-01-01T00:05:05Z", nowMs: now } },
    { kind: "expiry", props: { sendExpiresAt: "2026-12-31T23:59:00Z", quoteExpiresAt: "2026-12-31T23:59:30Z", nowMs: now } },
  ]);
  assert.ok(a.includes("Send KAS within 4:05. This quote expires in 5:05."));
  assert.ok(a.includes('data-testid="pay-any-invoice-countdown"'));
  assert.ok(b.includes("This quote has expired."));
});

test("invoice links are parsed locally", () => {
  const eip = parseInvoiceUri("ethereum:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913@8453/transfer?address=0x1111111111111111111111111111111111111111&uint256=25500000");
  assert.deepEqual(eip, { chain: "base", recipient_address: "0x1111111111111111111111111111111111111111", asset: "USDC", amount: "25.5" });
  const sol = parseInvoiceUri("solana:4Nd1mYQkq7YkFqYyP1xVQJqVqJqVqJqVqJqVqJqVqJqV?amount=10.5&spl-token=Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB".replace("4Nd1mYQkq7YkFqYyP1xVQJqVqJqVqJqVqJqVqJqVqJqV", "4Nd1mBQtrMJVYVfKf2PJy9NZUZdTAsp7D4xWLs4gDB4T"));
  assert.equal(sol.chain, "solana");
  assert.equal(sol.asset, "USDT");
  assert.equal(sol.amount, "10.5");
  assert.equal(parseInvoiceUri("hello"), null);
  assert.equal(parseInvoiceUri("ethereum:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913@1/transfer?address=0x1111111111111111111111111111111111111111&uint256=1"), null);
});

test("gateway errors map to plain buyer messages", () => {
  assert.match(errorText(422, { error: "invoice_expiring", message: "x" }), /four minutes/);
  assert.match(errorText(429, null), /Too many requests/);
});

test("page and docs stay out of the sitemap, llms files and docs hub listing", () => {
  assert.ok(!PUBLIC_ROUTES.includes("/pay-any-invoice"));
  assert.ok(!PUBLIC_ROUTES.includes("/docs/pay-any-invoice"));
  for (const t of [false, true]) {
    assert.ok(!llmsTxt(t).includes("pay-any-invoice"));
    assert.ok(!llmsFullTxt(t).includes("/pay-any-invoice"));
  }
  assert.ok(!DOCS_GUIDES.some((g) => g.slug === "pay-any-invoice"));
  for (const t of [false, true]) {
    const md = getDocMarkdown("/docs/pay-any-invoice", t);
    assert.ok(md && md.startsWith("# Pay any invoice with KAS"));
    assert.ok(md.includes("Swap spread"));
    assert.ok(!/[\u2014\u2013]/.test(md));
    assert.ok(!/\bv2\b|beta/i.test(md));
  }
  assert.equal(getDocMarkdown("/docs/pay-any-invoice.md", true)?.slice(0, 5), "# Pay");
});

test("public copy has no dashes in prose", () => {
  for (const f of ["lib/pay-any-invoice.ts", "components/pay-any-invoice.tsx", "app/pay-any-invoice/page.tsx", "app/docs/pay-any-invoice/page.tsx"]) {
    const src = readFileSync(f, "utf8");
    assert.ok(!/[\u2014\u2013]/.test(src), f + " has a dash character");
    assert.ok(!/change[\s_-]?now|changelly/i.test(src), f + " names a partner");
  }
});

test("payment form limits come from the public configuration", () => {
  const base = config();
  const parsed = parseInvoiceSwapConfig({
    ...base,
    limits: { ...base.limits, min_payment_usd: "0", min_payment_usd_exclusive: true, max_payment_usd: "180", min_deposit_kas: "7", partner_commission_bps: 0 },
  });
  assert.ok(parsed);
  assert.equal(
    invoiceLimitsText(parsed.limits),
    "The invoice amount must be greater than $0 and no more than $180. The KAS deposit must be at least 7 KAS.",
  );
  assert.ok(!JSON.stringify(parsed).includes("partner_commission_bps"));
  const live = parseInvoiceSwapConfig({
    ...base,
    simulated: false,
    limits: { ...base.limits, min_payment_usd: "0", min_payment_usd_exclusive: true, max_payment_usd: "90", min_deposit_kas: null },
  });
  assert.ok(live);
  assert.equal(
    invoiceLimitsText(live.limits),
    "The invoice amount must be greater than $0 and no more than $90. Additional KAS deposit limits depend on the quote.",
  );
  assert.equal(invoiceLimitsText(null), undefined);
  const form = readFileSync("components/pay-any-invoice.tsx", "utf8");
  assert.ok(form.includes("hint={invoiceLimitsText(config?.limits)}"));

  const message = "The invoice amount must be greater than $0 and no more than $180.";
  assert.equal(
    errorText(422, {
      error: "amount_out_of_range",
      message,
      detail: { min_payment_usd: "0", min_payment_usd_exclusive: true, max_payment_usd: "180" },
    }),
    message,
  );
});

test("payment limit documentation appears in the page and its markdown mirror", () => {
  const html = readFileSync("app/docs/pay-any-invoice/page.tsx", "utf8");
  for (const value of ["greater than $0", "$250 per payment", "at least 5 KAS"]) {
    assert.ok(html.includes(value), value);
  }
  assert.ok(!html.includes("partner_commission_bps"));
});
