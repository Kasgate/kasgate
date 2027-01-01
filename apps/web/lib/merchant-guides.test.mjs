import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const src = (p) => readFileSync(join(root, p), "utf8");
const DASH = /[–—]/;
const PARTNER = /change[s_-]?now|changelly/i;

test("homepage KasGate Pay card is LIVE, and both product cards use Explore CTAs with no Try demo", () => {
  const home = src("app/developers/page.tsx");
  assert.ok(!home.includes("Try demo"), "no Try demo on /");
  assert.ok(home.includes('cta: "Explore GateKeeper →"'));
  assert.ok(home.includes('cta: "Explore KasGate Pay →"'));
  const gk = home.slice(home.indexOf('id: "gatekeeper"'), home.indexOf('id: "kasgate-pay"'));
  const pay = home.slice(home.indexOf('id: "kasgate-pay"'), home.indexOf('id: "kasrelay"'));
  const liveBadge = 'badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]"';
  assert.ok(gk.includes('badge: "LIVE"') && gk.includes(liveBadge));
  assert.ok(pay.includes('badge: "LIVE"') && pay.includes(liveBadge), "KasGate Pay card shows the same green LIVE badge");
  for (const s of ["KAS, USDC, and USDT", "Pay Links", "In Person POS", "WooCommerce", "Shopify", "direct wallet settlement"]) assert.ok(pay.includes(s), s);
  assert.ok(!/non[- ]custodial|1:1 USDC payouts on Base/i.test(pay), "KasGate Pay card describes the full live suite");
});

test("WooCommerce and Shopify cards and chips link to the on-site setup guides", () => {
  const surfaces = src("components/pay-surfaces.tsx");
  assert.match(surfaces, /href: "\/docs\/woocommerce",\s*cta: "WooCommerce install guide"/);
  assert.match(surfaces, /href: "\/docs\/shopify",\s*cta: "Shopify setup guide"/);
  assert.ok(surfaces.includes('label: "WooCommerce", href: "/docs/woocommerce"'));
  assert.ok(surfaces.includes('label: "Shopify", href: "/docs/shopify"'));
});

test("/pay stablecoin anchor clears the sticky navbar", () => {
  assert.match(src("components/pay-stablecoin-explainer.tsx"), /<h2 id="pay-stablecoin" className="scroll-mt-24 /);
});

test("WooCommerce and Shopify setup guides exist, cover KAS, USDC and USDT, and keep clean public copy", () => {
  for (const page of [
    "app/docs/woocommerce/page.tsx",
    "app/docs/shopify/page.tsx",
  ]) {
    assert.ok(existsSync(join(root, page)), page + " exists");
    const text = src(page) + src("components/merchant-guide.tsx");
    assert.ok(src(page).includes("<GuideSourceLink"), page + " renders the source link");
    for (const s of ["KAS", "USDC", "USDT", "Testnet", "Mainnet", "/dashboard#dash-pay", "View source on GitHub", 'target="_blank" rel="noopener noreferrer"']) {
      assert.ok(text.includes(s), page + " mentions " + s);
    }
    assert.ok(text.includes("PLUGIN_URL"), page + " links the plugin source");
    assert.doesNotMatch(text, DASH, page + " has no em or en dashes");
    assert.doesNotMatch(text, PARTNER, page + " names no partners");
    assert.doesNotMatch(text, /v2/i, page + " has no v2");
    assert.doesNotMatch(text, /Beta/, page + " has no Beta");
    assert.doesNotMatch(text, /AI|bots?|agents?/, page + " has no AI or bot references");
    assert.doesNotMatch(text, /non-custodial/i, page + " uses plain wording");
    assert.doesNotMatch(text, /<img|url\(http/, page + " uses inline logos only");
  }
  const woo = src("app/docs/woocommerce/page.tsx");
  for (const s of ["Plugins &gt; Add New &gt; Upload Plugin", "WooCommerce &gt; Settings &gt; Payments &gt; KasGate Pay", "/?wc-api=kasgate_pay_webhook"]) assert.ok(woo.includes(s), s);
  const shopify = src("app/docs/shopify/page.tsx");
  for (const s of ["offsite payment", "kasgate-icon.png", "kaspa-icon.png", "direct wallet settlement"]) assert.ok(shopify.includes(s), s);
  assert.ok(src("components/pay-surfaces.tsx").includes('WOOCOMMERCE_PLUGIN_URL = "https://github.com/Kasgate/kasgate/tree/main/plugins/woocommerce-kasgate-pay"'));
  assert.ok(src("components/pay-surfaces.tsx").includes('SHOPIFY_PLUGIN_URL = "https://github.com/Kasgate/kasgate/tree/main/plugins/shopify-kasgate-pay"'));
});

test("/docs and /docs/pay cover the full live KasGate Pay suite with current copy", () => {
  const index = src("app/docs/page.tsx");
  for (const href of ["/docs/pay", "/docs/woocommerce", "/docs/shopify"]) assert.ok(index.includes('href: "' + href + '"'), "docs index links " + href);
  const pay = src("app/docs/pay/page.tsx");
  for (const s of ['href: merchantHref, title: "Pay Links"', '"/dashboard#dash-pay"', 'href: "/pos"', 'href: "/docs/woocommerce"', 'href: "/docs/shopify"', "auto.js", "multichain USDC/USDT", "Automatic onchain confirmation", "BIP-340 signed receipts", "/.well-known/kasgate-keys.json", "BUY_KAS_WITH_CARD_PATH", "CASH_OUT_KAS_PATH"]) {
    assert.ok(pay.includes(s), "/docs/pay covers " + s);
  }
  assert.ok(!pay.includes("Mainnet Beta"), "/docs/pay no longer says Mainnet Beta");
  for (const text of [index, pay]) {
    assert.doesNotMatch(text, DASH, "docs copy has no em or en dashes");
    assert.doesNotMatch(text, PARTNER, "docs copy names no partners");
  }
  assert.doesNotMatch(pay.replace(/PaySessionV2|pay-v2|PayV2|kasgate-receipt-v1|KasGate-Receipt-v1/g, ""), /v2/i, "/docs/pay has no v2 in KasGate Pay copy");
});

test("/pos unlock screen links first time merchants to the dashboard and the /docs/pay POS how to", () => {
  const pos = src("components/pos-counter.tsx");
  const help = pos.slice(pos.indexOf('data-testid="pos-unlock-help"') - 200, pos.indexOf('data-testid="pos-unlock-help"') + 700);
  assert.ok(pos.indexOf('data-testid="pos-unlock-submit"') < pos.indexOf('data-testid="pos-unlock-help"'), "helper sits below the Unlock Register button");
  assert.ok(help.includes("New to KasGate POS? Create your Merchant ID and staff PIN in the"));
  assert.ok(help.includes('<Link href="/dashboard#dash-pay"'));
  assert.ok(help.includes('<Link href="/docs/pay#pos-setup"'));
  assert.ok(help.includes("Merchant Dashboard") && help.includes("How POS works"));
  const docs = src("app/docs/pay/page.tsx");
  assert.match(docs, /<section id="pos-setup"[^>]*className="[^"]*scroll-mt-24/);
  const section = docs.slice(docs.indexOf('id="pos-setup"'), docs.indexOf("</section>", docs.indexOf('id="pos-setup"')));
  for (const s of ["4 to 8 digits", 'href="/dashboard#dash-pay"', 'href="/pos"', "QR charge", "payout settings"]) assert.ok(section.includes(s), s);
  assert.equal((section.match(/<li>/g) || []).length, 3, "three steps");
  assert.doesNotMatch(section + help, /[\u2013\u2014]/, "no em or en dashes");
  assert.doesNotMatch(section, /\bv2\b/i);
});
