import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import {
  HOME_SEO,
  OG_IMAGE_ALT,
  OG_IMAGE_URL,
  PRIVATE_PATHS,
  PUBLIC_ROUTES,
  homeMetadata,
  llmsTxt,
  organizationJsonLd,
  pageMetadata,
  robotsRules,
  rootNetworkMetadata,
  ABOUT_SEO,
  FOUNDER_PORTRAIT_PATH,
  aboutPageJsonLd,
  founderPersonJsonLd,
  serializeJsonLd,
  sitemapEntries,
  softwareApplicationJsonLd,
  webSiteJsonLd,
} from "./seo.ts";

const root = fileURLToPath(new URL("..", import.meta.url));
const FORBIDDEN = new RegExp(["change" + "now", "change" + "lly", "0" + "\\.4\\s?%", "small " + "flat minimum"].join("|"), "i");

// ---- /llms.txt ---------------------------------------------------------------------------------------------------

test("llms.txt mainnet: states KasGate is live and covers KasGate Pay and GateKeeper", () => {
  const txt = llmsTxt(false);
  for (const fact of [
    "KasGate is LIVE on kaspa:mainnet",
    "https://kasgate.app",
    "https://gw.kasgate.app",
    "https://api.kasgate.app",
    "auto.js",
    "Direct KAS",
    "0.75%",
    "26.67 KAS",
    "USDC on Base",
    "USDT on BNB",
    "USDT on Solana",
    "0% onchain protocol fee",
    "locked quotes include conversion, network, and swap liquidity partner costs",
    "HTTP 402 Payment Required",
    "1.0%",
    "max(ceil(1% of the price), 0.2 KAS)",
    "0.4 KAS to the owner and 0.2 KAS as the fee",
    "https://testnet.kasgate.app",
    "kaspa:testnet-10",
    "https://kasgate.app/pay",
    "https://kasgate.app/gatekeeper",
    "https://kasgate.app/quickstart",
    "https://kasgate.app/docs",
    "https://kasgate.app/directory",
    "GET https://gw.kasgate.app/v1/public/feed",
  ]) assert.ok(txt.includes(fact), "mainnet llms.txt missing: " + fact);
  assert.doesNotMatch(txt, /Mainnet\s+is not launched/i);
  assert.doesNotMatch(txt, FORBIDDEN);
});

test("llms.txt testnet: labels the TN10 sandbox and points to live Mainnet", () => {
  const txt = llmsTxt(true);
  for (const fact of ["kaspa:testnet-10", "sandbox", "https://testnet.kasgate.app", "https://gw-testnet.kasgate.app", "KasGate is live on kaspa:mainnet", "https://kasgate.app"]) {
    assert.ok(txt.includes(fact), "testnet llms.txt missing: " + fact);
  }
  assert.doesNotMatch(txt, FORBIDDEN);
});

test("llms.txt route replaces the static public file and serves text/plain", () => {
  assert.equal(existsSync(join(root, "public/llms.txt")), false);
  const route = readFileSync(join(root, "app/llms.txt/route.ts"), "utf8");
  assert.match(route, /text\/plain; charset=utf-8/);
  assert.match(route, /llmsTxt\(\)/);
});

test("llms.txt: both networks advertise the GateKeeper MPP method kaspa rail and /docs/mpp", () => {
  for (const [isTestnet, site] of [[false, "https://kasgate.app"], [true, "https://testnet.kasgate.app"]]) {
    const txt = llmsTxt(isTestnet);
    for (const fact of ['method="kaspa"', "WWW-Authenticate: Payment", "Authorization: Payment", "Payment-Receipt", site + "/docs/mpp"]) {
      assert.ok(txt.includes(fact), (isTestnet ? "testnet" : "mainnet") + " llms.txt missing: " + fact);
    }
    assert.doesNotMatch(txt, FORBIDDEN);
  }
  const main = llmsTxt(false);
  assert.ok(main.includes("https://github.com/Kasgate/kasgate/blob/main/docs/specs/mpp-method-kaspa-01.md"));
  assert.ok(main.includes("https://gw.kasgate.app/.well-known/kasgate-keys.json"));
});

test("MPP docs page: testnet examples use /p/kaspa-network, mainnet examples use /p/gatekeeper/l1/network", () => {
  const mpp = readFileSync(join(root, "app/docs/mpp/page.tsx"), "utf8");
  assert.ok(mpp.includes('const resourcePath = IS_TESTNET ? "/p/kaspa-network" : "/p/gatekeeper/l1/network";'));
  assert.ok(mpp.includes("const resource = gatewayUrl + resourcePath;"));
  assert.ok(!mpp.includes('gatewayUrl + "/p/gatekeeper/l1/network"'));
});

test("MPP docs page: documents prepaid debit nonce source, RFC 9530 digest, and signature formats", () => {
  const mpp = readFileSync(join(root, "app/docs/mpp/page.tsx"), "utf8");
  for (const s of ["POST /v1/prepaid/challenge", "methodDetails.nonce", "is not the debit nonce", 'href="/docs/any-language"', "digest=&quot;sha-256=:&lt;base64&gt;:&quot;", "RFC 9530", "challenge.digest", "JSON serialized signed Kaspa transaction", "128 hex character BIP 340 Schnorr signature"]) {
    assert.ok(mpp.includes(s), "/docs/mpp missing: " + s);
  }
  assert.ok((mpp.match(/href="\/docs\/any-language"/g) ?? []).length >= 2, "any language linked from section and footer");
});

test("llms.txt: both networks describe walletless merchant sign up and buyer tax receipts", () => {
  for (const [isTestnet, site, gw] of [[false, "https://kasgate.app", "https://gw.kasgate.app"], [true, "https://testnet.kasgate.app", "https://gw-testnet.kasgate.app"]]) {
    const txt = llmsTxt(isTestnet);
    for (const fact of ["6 digit email code", "passkey", "25 column tax CSV", "1 page PDF receipt", "/pay/receipt/<session_id>", "Orders & Receipts", site + "/onboarding", gw + "/.well-known/kasgate-keys.json"]) {
      assert.ok(txt.includes(fact), (isTestnet ? "testnet" : "mainnet") + " llms.txt missing: " + fact);
    }
    assert.doesNotMatch(txt, FORBIDDEN);
    assert.doesNotMatch(txt, /[\u2014\u2013]/);
  }
});

test("KasGate Pay docs cover walletless onboarding and buyer tax receipt downloads, dash free", () => {
  const pay = readFileSync(join(root, "app/docs/pay/page.tsx"), "utf8");
  const start = pay.indexOf('id="walletless-onboarding"');
  const end = pay.indexOf("Step 1: add the script");
  assert.ok(start > 0 && end > start, "new sections sit before Step 1");
  const added = pay.slice(start, end);
  for (const s of ["6 digit code", "Passkey.", "Kaspa wallet.", 'href="/onboarding"', 'href="/login"', "Download Tax CSV", "25 column tax CSV", "Print or Save PDF", "1 page receipt", "/pay/receipt/&lt;session_id&gt;", "Orders &amp; Receipts", "BIP 340 signature", "/.well-known/kasgate-keys.json", "TESTNET_GATEWAY_URL", "MAINNET_GATEWAY_URL"]) {
    assert.ok(added.includes(s), "/docs/pay new sections missing: " + s);
  }
  const textNodes = [...added.replace(/<code[\s\S]*?<\/code>/g, "<code></code>").matchAll(/>([^<>{}]+)</g)].map((m) => m[1]).filter((t) => !t.includes("/"));
  for (const chunk of textNodes) assert.doesNotMatch(chunk, /[A-Za-z0-9]-[A-Za-z0-9]|[\u2014\u2013]/, "dash in new docs prose: " + chunk.trim());
  assert.doesNotMatch(added, FORBIDDEN);
  assert.doesNotMatch(added, /\bv2\b/i);
  for (const f of ["shopify", "woocommerce"]) {
    assert.ok(readFileSync(join(root, "app/docs/" + f + "/page.tsx"), "utf8").includes("6 digit email code, a passkey, or your Kaspa wallet"), f + " guide mentions walletless sign in");
  }
});

// ---- sitemap -----------------------------------------------------------------------------------------------------

function pageRoutes(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) pageRoutes(p, out);
    else if (name === "page.tsx") {
      const r = "/" + relative(join(root, "app"), dir).split("\\").join("/");
      out.push(r === "/." || r === "/" ? "/" : r.replace(/\/$/, ""));
    }
  }
  return out;
}

test("sitemap: mainnet lists every public page and excludes account, api and testnet-only routes", () => {
  const entries = sitemapEntries(false);
  const urls = entries.map((e) => e.url);
  assert.deepEqual(urls, PUBLIC_ROUTES.map((p) => (p === "/" ? "https://kasgate.app" : "https://kasgate.app" + p)));
  for (const must of ["https://kasgate.app", "https://kasgate.app/pay", "https://kasgate.app/gatekeeper", "https://kasgate.app/quickstart", "https://kasgate.app/docs", "https://kasgate.app/docs/pay", "https://kasgate.app/docs/mpp", "https://kasgate.app/directory", "https://kasgate.app/legal/privacy", "https://kasgate.app/legal/terms"]) {
    assert.ok(urls.includes(must), "sitemap missing " + must);
  }
  for (const u of urls) {
    assert.doesNotMatch(u, /\/(dashboard|login|onboarding|beta|api)(\/|$)/, u);
    assert.ok(u.startsWith("https://kasgate.app"), u);
  }
  // Every page.tsx is either in the sitemap or explicitly excluded.
  const excluded = ["/dashboard", "/login", "/onboarding", "/onboarding/assistant", "/onboarding/assistant/[session_id]", "/signup", "/beta", "/pay/[slug]", "/pay/receipt/[sessionId]", "/pos", "/pay-any-invoice", "/docs/pay-any-invoice"];
  const all = pageRoutes(join(root, "app")).map((r) => (r === "/." ? "/" : r));
  for (const r of all) assert.ok(PUBLIC_ROUTES.includes(r) || excluded.includes(r), "unaudited page route: " + r);
  for (const r of PUBLIC_ROUTES) assert.ok(all.includes(r), "sitemap route has no page: " + r);
  for (const r of excluded) assert.ok(all.includes(r), "excluded route missing: " + r);
});

test("sitemap: testnet returns no entries", () => {
  assert.deepEqual(sitemapEntries(true), []);
});

test("MPP docs page: linked from /docs and /docs/gatekeeper, dash free prose, no partner or version labels", () => {
  const docs = readFileSync(join(root, "app/docs/page.tsx"), "utf8");
  assert.ok(docs.includes('href: "/docs/mpp"'), "/docs links to /docs/mpp");
  const gk = readFileSync(join(root, "app/docs/gatekeeper/page.tsx"), "utf8");
  assert.ok(gk.includes('href="/docs/mpp"'), "/docs/gatekeeper links to /docs/mpp");
  const mpp = readFileSync(join(root, "app/docs/mpp/page.tsx"), "utf8");
  for (const s of ["WWW-Authenticate: Payment", "Authorization: Payment", "Payment-Receipt", '"txid"', '"rawTx"', '"prepaid"', 'intent="session"', "/.well-known/kasgate-keys.json", "https://github.com/Kasgate/kasgate/blob/main/docs/specs/mpp-method-kaspa-01.md", 'href="/docs/gatekeeper"', "TESTNET_GATEWAY_URL", "MAINNET_GATEWAY_URL"]) {
    assert.ok(mpp.includes(s), "/docs/mpp missing: " + s);
  }
  assert.ok(PUBLIC_ROUTES.includes("/docs/mpp"));
  assert.doesNotMatch(mpp, /[\u2014\u2013]/, "no em or en dashes on /docs/mpp");
  // JSX text nodes are prose: technical identifiers live inside <code>, so prose must not use hyphens.
  const noCode = mpp.replace(/<code[\s\S]*?<\/code>/g, "<code></code>").replace(/const \w+ = `[^]*?`;/g, "");
  const textNodes = [...noCode.matchAll(/>([^<>{}]+)</g)].map((m) => m[1]).filter((t) => !t.includes("/"));
  assert.ok(textNodes.length > 20, "found prose text nodes");
  for (const chunk of textNodes) {
    assert.doesNotMatch(chunk, /[A-Za-z0-9]-[A-Za-z0-9]/, "prose hyphen in MPP prose: " + chunk.trim());
  }
  // Prose strings: metadata and card descriptions.
  for (const m of mpp.matchAll(/(?:title|socialTitle|description|use|detail|direction):\s*"([^"]*)"/g)) {
    assert.doesNotMatch(m[1], /[\u2014\u2013]/, m[1]);
  }
  assert.doesNotMatch(mpp, FORBIDDEN);
  // kaspa-exact-v2 is the GateKeeper protocol scheme identifier, allowed only inside a <code> span.
  assert.doesNotMatch(mpp.replace(/<code[^>]*>kaspa-exact-v2<\/code>/g, ""), /\bv2\b/i);
  assert.ok(!mpp.replace(/<code[\s\S]*?<\/code>/g, "").includes("kaspa-exact-v2"), "kaspa-exact-v2 only inside code");
});

// ---- robots ------------------------------------------------------------------------------------------------------

test("robots: mainnet allows public pages, disallows private paths, advertises sitemap", () => {
  const r = robotsRules(false);
  assert.deepEqual(r.rules, { userAgent: "*", allow: "/", disallow: [...PRIVATE_PATHS] });
  for (const p of ["/api/", "/dashboard", "/login", "/onboarding"]) assert.ok(PRIVATE_PATHS.includes(p), p);
  assert.equal(r.sitemap, "https://kasgate.app/sitemap.xml");
});

test("robots: testnet disallows everything and has no sitemap", () => {
  assert.deepEqual(robotsRules(true), { rules: { userAgent: "*", disallow: "/" } });
});

// ---- metadata ----------------------------------------------------------------------------------------------------

test("root metadata: network-aware metadataBase, testnet noindex/nofollow", () => {
  assert.equal(String(rootNetworkMetadata(false).metadataBase), "https://kasgate.app/");
  assert.equal(rootNetworkMetadata(false).robots, undefined);
  assert.equal(String(rootNetworkMetadata(true).metadataBase), "https://testnet.kasgate.app/");
  assert.deepEqual(rootNetworkMetadata(true).robots, { index: false, follow: false });
  const layout = readFileSync(join(root, "app/layout.tsx"), "utf8");
  assert.match(layout, /\.\.\.rootNetworkMetadata\(\)/);
  assert.ok(!layout.includes("small " + "flat minimum"));
});

test("page metadata helper: canonical, Open Graph and Twitter card with the shared og image", () => {
  const m = pageMetadata({ title: "Quickstart", description: "Desc", path: "/quickstart" }, false);
  assert.equal(m.title, "Quickstart");
  assert.equal(m.description, "Desc");
  assert.equal(m.alternates?.canonical, "/quickstart");
  assert.equal(m.openGraph?.url, "https://kasgate.app/quickstart");
  assert.equal(m.openGraph?.title, "Quickstart");
  assert.equal(m.openGraph?.description, "Desc");
  assert.equal(OG_IMAGE_URL, "https://kasgate.app/og.png?v=4");
  assert.deepEqual(m.openGraph?.images, [{ url: OG_IMAGE_URL, width: 1200, height: 630, alt: m.openGraph.images[0].alt }]);
  assert.equal(m.twitter?.card, "summary_large_image");
  assert.equal(m.twitter?.title, "Quickstart");
  assert.equal(m.twitter?.description, "Desc");
  assert.deepEqual(m.twitter?.images, [{ url: OG_IMAGE_URL, alt: OG_IMAGE_ALT }]);
  const t = pageMetadata({ title: "Quickstart", description: "Desc", path: "/quickstart" }, true);
  assert.equal(t.openGraph?.url, "https://testnet.kasgate.app/quickstart");
  const d = pageMetadata({ title: "API Directory", description: "D", path: "/directory", alternates: { types: { "application/json": "/directory/manifest.json" } } }, false);
  assert.deepEqual(d.alternates, { types: { "application/json": "/directory/manifest.json" }, canonical: "/directory" });
});

test("socialTitle overrides Open Graph and Twitter titles without changing the page title", () => {
  const m = pageMetadata({ title: "Docs", socialTitle: "KasGate Docs", description: "D", path: "/docs" }, false);
  assert.equal(m.title, "Docs");
  assert.equal(m.openGraph?.title, "KasGate Docs");
  assert.equal(m.twitter?.title, "KasGate Docs");
});

test("/docs uses social title 'KasGate Docs'; /pay descriptions mention getting paid online and in your store", () => {
  const docs = readFileSync(join(root, "app/docs/page.tsx"), "utf8");
  assert.match(docs, /title: "Docs", socialTitle: "KasGate Docs"/);
  const pay = readFileSync(join(root, "app/pay/page.tsx"), "utf8");
  const descs = [...pay.matchAll(/description:\s*"([^"]+)"/g)].map((x) => x[1]);
  assert.equal(descs.length, 2);
  for (const d of descs) {
    for (const s of ["get paid online and in your store", "local currency"]) assert.ok(d.toLowerCase().includes(s), d);
    assert.doesNotMatch(d, FORBIDDEN);
  }
});

test("homepage metadata covers KasGate Pay and GateKeeper, no outdated fee copy", () => {
  for (const isTestnet of [false, true]) {
    const m = homeMetadata(isTestnet);
    const title = m.title.absolute;
    for (const s of ["KasGate", "Get paid online and in your store"]) assert.ok(title.includes(s), title);
    for (const s of ["Shopify", "WooCommerce", "The Payment Layer for Humans and AI", "Powered by Kaspa"]) assert.ok(m.description.includes(s), m.description);
    assert.equal(m.alternates?.canonical, "/");
    assert.equal(m.openGraph?.url, isTestnet ? "https://testnet.kasgate.app" : "https://kasgate.app");
    assert.doesNotMatch(title + m.description, FORBIDDEN);
  }
  assert.match(HOME_SEO.mainnet.description, /Kaspa/);
  assert.match(HOME_SEO.testnet.description, /Testnet 10/);
});

test("every public page uses the shared metadata helper with its own path", () => {
  for (const p of PUBLIC_ROUTES) {
    const src = readFileSync(join(root, "app", p === "/" ? "" : p, "page.tsx"), "utf8");
    if (p === "/") assert.match(src, /export const metadata = homeMetadata\(\);/);
    else assert.ok(src.includes('path: "' + p + '"') && src.includes("pageMetadata("), p);
  }
});

// ---- JSON-LD -----------------------------------------------------------------------------------------------------

test("JSON-LD serialization escapes '<' so script tags cannot be broken out of", () => {
  const out = serializeJsonLd({ a: "<\/script><script>alert(1)<\/script>" });
  assert.doesNotMatch(out, /</);
  assert.equal(JSON.parse(out).a, "<\/script><script>alert(1)<\/script>");
});

test("JSON-LD: Organization and WebSite", () => {
  const org = organizationJsonLd(false);
  assert.equal(org["@type"], "Organization");
  assert.equal(org.name, "KasGate");
  assert.equal(org.url, "https://kasgate.app");
  assert.equal(org.logo, "https://kasgate.app/icon-192.png");
  assert.deepEqual(org.sameAs, BRAND_SAME_AS_EXPECTED);
  assert.equal(webSiteJsonLd(false).url, "https://kasgate.app");
  assert.equal(webSiteJsonLd(true).url, "https://testnet.kasgate.app");
  assert.equal(webSiteJsonLd(false)["@type"], "WebSite");
});

const BRAND_SAME_AS_EXPECTED = [
  "https://x.com/KasGateHQ",
  "https://github.com/Kasgate/kasgate",
  "https://www.npmjs.com/package/@kasgate/mcp-server",
];
const BRAND_DESCRIPTION_EXPECTED =
  "The Payment Layer for Humans and AI. Powered by Kaspa. Get paid online and in your store, or add payments to your app or AI agent.";

test("JSON-LD: Organization and WebSite carry brand entity fields and sameAs links on both networks", () => {
  for (const [isTestnet, site] of [[false, "https://kasgate.app"], [true, "https://testnet.kasgate.app"]]) {
    for (const [type, data] of [["Organization", organizationJsonLd(isTestnet)], ["WebSite", webSiteJsonLd(isTestnet)]]) {
      assert.equal(data["@type"], type);
      assert.equal(data.name, "KasGate", type);
      assert.equal(data.alternateName, "KasGate Pay", type);
      assert.equal(data.url, site, type);
      assert.equal(data.logo, site + "/icon-192.png", type);
      assert.equal(data.description, BRAND_DESCRIPTION_EXPECTED, type);
      assert.deepEqual(data.sameAs, BRAND_SAME_AS_EXPECTED, type);
      for (const field of [data.name, data.alternateName, data.description]) {
        assert.doesNotMatch(field, /[\u2010-\u2015-]/, type + " brand copy must be dash free");
        assert.doesNotMatch(field, /\bV2\b/, type);
      }
      const out = serializeJsonLd(data);
      assert.doesNotMatch(out, /</);
      assert.deepEqual(JSON.parse(out), data);
    }
  }
});

test("JSON-LD: serialized brand data escapes '<' as \\u003c", () => {
  const out = serializeJsonLd({ ...organizationJsonLd(false), name: "</script><script>alert(1)</script>" });
  assert.doesNotMatch(out, /</);
  assert.match(out, /\\u003c\/script>/);
  assert.equal(JSON.parse(out).name, "</script><script>alert(1)</script>");
});

test("JSON-LD: brand logo /icon-192.png exists and is a 192x192 PNG", () => {
  const icon = join(root, "public", "icon-192.png");
  assert.ok(existsSync(icon), "apps/web/public/icon-192.png must exist");
  const buf = readFileSync(icon);
  assert.deepEqual([...buf.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  assert.equal(buf.toString("ascii", 12, 16), "IHDR");
  assert.equal(buf.readUInt32BE(16), 192);
  assert.equal(buf.readUInt32BE(20), 192);
});

test("JSON-LD: SoftwareApplication for KasGate Pay and GateKeeper is network-aware", () => {
  const pay = softwareApplicationJsonLd("pay", false);
  assert.equal(pay["@type"], "SoftwareApplication");
  assert.equal(pay.name, "KasGate Pay");
  assert.equal(pay.url, "https://kasgate.app/pay");
  assert.match(pay.description, /Kaspa mainnet/);
  const gk = softwareApplicationJsonLd("gatekeeper", true);
  assert.equal(gk.url, "https://testnet.kasgate.app/gatekeeper");
  assert.match(gk.description, /HTTP 402/);
  assert.match(gk.description, /testnet-10/);
  for (const d of [pay, gk, organizationJsonLd(), webSiteJsonLd(false)]) assert.doesNotMatch(JSON.stringify(d), FORBIDDEN);
});

// ---- Seller FAQ and "No answer, no charge" ------------------------------------------------------------------

const PARTNER_NAMES = new RegExp(["change" + "now", "change" + "lly", "top" + "per", "uphold", "guard" + "arian", "tran" + "sak", "moon" + "pay", "simp" + "lex"].join("|"), "i");
const INTERNAL_REFS = new RegExp(["chief of " + "staff", "\\bKA-\\d", "\\bSUE-\\d", "/work" + "space/"].join("|"), "i");
const IDENTIFIERS = ["kaspa-exact-v2", "X-KasGate-Credit", "X-KasGate-Prepaid-Receipt", "/go/sell-kas", "/go/buy-kas"];

function readSrc(rel) {
  return readFileSync(join(root, rel), "utf8");
}

/** Visible JSX prose: drop code blocks, code spans and template literals, then take text nodes and prose string props. */
function jsxProse(src) {
  const noCode = src.replace(/<code[\s\S]*?<\/code>/g, "<code></code>").replace(/const \w+ = `[^`]*`;/g, "");
  const nodes = [...noCode.matchAll(/>([^<>{}]+)</g)].map((m) => m[1]).filter((t) => t.trim() && !t.includes("/"));
  const props = [...noCode.matchAll(/(?:title|body|detail|use):\s*"([^"]*)"/g)].map((m) => m[1]);
  return [...nodes, ...props];
}

function assertCleanProse(chunks, label) {
  assert.ok(chunks.length > 0, label + ": found prose");
  for (const chunk of chunks) {
    assert.doesNotMatch(chunk, /[\u2014\u2013]/, label + ": em or en dash: " + chunk.trim());
    assert.doesNotMatch(chunk, /-/, label + ": hyphen in prose: " + chunk.trim());
    assert.doesNotMatch(chunk, /\bnon[- ]?crypto\b/i, label + ": non crypto label: " + chunk.trim());
  }
}

test("Seller FAQ for stores new to crypto on /docs/pay, linked from /pay and /docs", () => {
  const pay = readSrc("app/docs/pay/page.tsx");
  const start = pay.indexOf('<section id="seller-faq"');
  const end = pay.indexOf("Step 1: add the script");
  assert.ok(start > 0 && end > start, "seller FAQ sits before Step 1");
  const faq = pay.slice(start, end);
  assert.match(faq, /className="[^"]*scroll-mt-24[^"]*"/);
  assert.ok(faq.includes("Seller FAQ for stores new to crypto"));
  for (const q of ["What is KAS?", "Do I need a crypto wallet to start?", "When do I get paid?", "How do I cash out?"]) {
    assert.ok(faq.includes(q), "seller FAQ missing: " + q);
  }
  for (const s of ["confirm within seconds", "a tiny fraction of a cent", "USDC or USDT", "6 digit email code", "passkey", "one tap sign in", "payout address", "zero custody", "KasGate never holds", "CASH_OUT_KAS_PATH", "BUY_KAS_WITH_CARD_PATH", "/go/sell-kas", "/go/buy-kas", "non custodial third party partner", "new tab"]) {
    assert.ok(faq.includes(s), "seller FAQ missing: " + s);
  }
  assert.equal((faq.match(/target="_blank"/g) ?? []).length, 2, "cash out and buy links open in a new tab");
  assert.doesNotMatch(faq, PARTNER_NAMES);
  assert.doesNotMatch(faq, FORBIDDEN);
  assert.doesNotMatch(faq, /\bv2\b/i, "no v2 labels in the seller FAQ");
  assert.doesNotMatch(faq, /\d+(\.\d+)?\s?%|ref_id/, "no commission percentages");
  assert.doesNotMatch(faq, INTERNAL_REFS);
  assertCleanProse(jsxProse(faq), "seller FAQ");

  for (const rel of ["app/pay/page.tsx", "app/docs/page.tsx"]) {
    const src = readSrc(rel);
    assert.ok(src.includes('href="/docs/pay#seller-faq"'), rel + " links to /docs/pay#seller-faq");
    const i = src.indexOf('href="/docs/pay#seller-faq"');
    assertCleanProse(jsxProse(src.slice(i, i + 200)), rel + " jump link");
  }
});

test("No answer, no charge trust guarantee on /docs/gatekeeper, /docs/mpp and /gatekeeper, grounded and dash free", () => {
  for (const rel of ["app/docs/gatekeeper/page.tsx", "app/docs/mpp/page.tsx"]) {
    const src = readSrc(rel);
    const start = src.indexOf('<section id="no-answer-no-charge"');
    assert.ok(start > 0, rel + " has the no answer, no charge section");
    const end = src.indexOf("</section>", start);
    const sec = src.slice(start, end);
    assert.match(sec, /className="[^"]*scroll-mt-24[^"]*"/);
    for (const s of ["No answer, no charge", 'intent=&quot;session&quot;', 'intent=&quot;charge&quot;', "kaspa-exact-v2", 'status: &quot;refunded&quot;', "X-KasGate-Prepaid-Receipt", "15 minute window", "mid request", "3 total attempts within", "10 minutes", "X-KasGate-Credit", "seller share", "on by", "opt out", "P2PK Schnorr payer key", "treasury fee is not reversed", "<code className=\"font-mono text-zinc-300\">4xx</code>", "not refunded", "Oversized upstream", "not credited", "cannot be reversed"]) {
      assert.ok(sec.includes(s), rel + " trust section missing: " + s);
    }
    // The protocol scheme identifier only ever appears inside a code span.
    const outsideCode = sec.replace(/<code[\s\S]*?<\/code>/g, "");
    assert.ok(!outsideCode.includes("kaspa-exact-v2"), rel + ": kaspa-exact-v2 outside code");
    for (const id of IDENTIFIERS) assert.ok(!outsideCode.includes(id), rel + ": identifier outside code: " + id);
    assert.doesNotMatch(sec, PARTNER_NAMES);
    assert.doesNotMatch(sec, FORBIDDEN);
    assert.doesNotMatch(sec, /\d+(\.\d+)?\s?%|ref_id/);
    assert.doesNotMatch(sec, INTERNAL_REFS);
    assertCleanProse(jsxProse(sec), rel + " trust section");
  }
  for (const rel of ["app/docs/gatekeeper/page.tsx", "app/docs/mpp/page.tsx"]) {
    const src = readSrc(rel);
    const start = src.indexOf('<section id="no-answer-no-charge"');
    const sec = src.slice(start, src.indexOf("</section>", start));
    for (const s of ["failing response carries the", "short grace period", "background sweep", "opt out of timeout credits specifically", "not credited on direct Layer 1 payments", "Prepaid calls do refund them.", "do not prove a P2PK Schnorr payer", '>k402</code>', '>x402</code>', '>txid</code>', '>rawTx</code>']) {
      assert.ok(sec.includes(s), rel + " trust section missing Round 2 detail: " + s);
    }
    assert.ok(!sec.includes("retries are used or the 10 minute window"), rel + " still uses the old credit timing wording");
  }
  const mppR2 = readSrc("app/docs/mpp/page.tsx");
  assert.ok(!mppR2.includes("The same rules apply to <code className=" + JSON.stringify("font-mono text-zinc-300") + ">x402</code> and"), "/docs/mpp no longer claims k402 follows every rule");
  assert.ok(mppR2.includes("payments get the same free retries on the same transaction ID, but they do not get"), "/docs/mpp states k402 retries without credit");
  const mpp = readSrc("app/docs/mpp/page.tsx");
  assert.ok(mpp.includes('href="/docs/gatekeeper#no-answer-no-charge"'), "/docs/mpp links to the GateKeeper section");
  const overview = readSrc("app/gatekeeper/page.tsx");
  assert.ok(overview.includes("data-gatekeeper-no-answer-no-charge"), "/gatekeeper has the callout");
  assert.ok(overview.includes('href="/docs/gatekeeper#no-answer-no-charge"'), "/gatekeeper callout links to the guide");
  const i = overview.indexOf("data-gatekeeper-no-answer-no-charge");
  const callout = overview.slice(i, overview.indexOf("</div>", i));
  assert.ok(callout.includes("No answer, no charge."));
  assertCleanProse(jsxProse(callout), "/gatekeeper callout");
});

test("llms.txt: both networks list the seller FAQ and the No answer, no charge guarantee, dash free", () => {
  for (const [isTestnet, site] of [[false, "https://kasgate.app"], [true, "https://testnet.kasgate.app"]]) {
    const label = isTestnet ? "testnet" : "mainnet";
    const txt = llmsTxt(isTestnet);
    const startMarker = "Seller FAQ for stores new to crypto";
    assert.ok(txt.includes(startMarker), label + " llms.txt missing seller FAQ");
    assert.ok(txt.includes("Seller FAQ: " + site + "/docs/pay#seller-faq"), label + " llms.txt missing seller FAQ link");
    assert.ok(txt.includes("No answer, no charge"), label + " llms.txt missing trust guarantee");
    const lines = txt.split("\n");
    const blocks = [];
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (line.includes("Seller FAQ for stores new to crypto")) {
        blocks.push(lines.slice(i, i + 2).join("\n"));
      } else if (line.startsWith("## No answer, no charge")) {
        let j = i + 1;
        while (j < lines.length && !lines[j].startsWith("## ")) j++;
        blocks.push(lines.slice(i, j).join("\n"));
      } else if (line.startsWith("- No answer, no charge")) {
        let j = i + 1;
        while (j < lines.length && lines[j].startsWith("  ")) j++;
        blocks.push(lines.slice(i, j).join("\n"));
      }
    }
    assert.equal(blocks.length, 2, label + " llms.txt has the seller FAQ and trust guarantee blocks");
    const block = blocks.join("\n");
    for (const s of ['status: "refunded"', "X-KasGate-Prepaid-Receipt", "15 minute window", "3 total attempts within 10 minutes", "X-KasGate-Credit", "4xx", "delivered answer", "refunded", "not credited", "opt out", "opt out of timeout credits specifically", "short grace period", "X-KasGate-Credit", "k402", "rawTx", "txid only", "do not prove a P2PK Schnorr payer key", "P2PK Schnorr", "direct Layer 1 payments", "Prepaid calls do refund them", 'intent="session"', 'intent="charge"', site + "/docs/gatekeeper#no-answer-no-charge", site + "/docs/mpp#no-answer-no-charge"]) {
      assert.ok(block.includes(s), label + " llms.txt added lines missing: " + s);
    }
    let prose = block;
    for (const id of [...IDENTIFIERS, "kaspa:testnet-10"]) prose = prose.split(id).join("");
    prose = prose.replace(/https?:\/\/\S+/g, "");
    prose = prose.replace(/^\s*- /gm, "");
    assert.doesNotMatch(prose, /[\u2014\u2013]/, label + " llms.txt added lines: em or en dash");
    assert.doesNotMatch(prose, /-/, label + " llms.txt added lines: hyphen: " + prose);
    assert.doesNotMatch(block, PARTNER_NAMES);
    assert.doesNotMatch(block, FORBIDDEN);
    assert.doesNotMatch(block, /\d+(\.\d+)?\s?%/);
    assert.doesNotMatch(block, INTERNAL_REFS);
  }
});

// ---- No code seller listing wizard (/sell) and MCP server guide (/docs/mcp) ------------------------------------

test("/sell and /docs/mcp are public routes in the mainnet sitemap and in llms.txt on both networks", () => {
  for (const p of ["/sell", "/docs/mcp"]) {
    assert.ok(PUBLIC_ROUTES.includes(p), p + " missing from PUBLIC_ROUTES");
    assert.ok(!PRIVATE_PATHS.includes(p), p + " must not be private");
  }
  const urls = sitemapEntries(false).map((e) => e.url);
  assert.ok(urls.includes("https://kasgate.app/sell"), "sitemap missing /sell");
  assert.ok(urls.includes("https://kasgate.app/docs/mcp"), "sitemap missing /docs/mcp");
  assert.deepEqual(sitemapEntries(true), [], "testnet sitemap stays empty (sandbox is noindex)");
  for (const isTestnet of [false, true]) {
    const site = isTestnet ? "https://testnet.kasgate.app" : "https://kasgate.app";
    const txt = llmsTxt(isTestnet);
    assert.ok(txt.includes("- " + site + "/sell: "), "llms.txt missing /sell");
    assert.ok(txt.includes("- " + site + "/docs/mcp: "), "llms.txt missing /docs/mcp");
  }
  for (const [rel, path] of [["app/sell/page.tsx", "/sell"], ["app/docs/mcp/page.tsx", "/docs/mcp"]]) {
    const src = readSrc(rel);
    assert.ok(src.includes('path: "' + path + '"') && src.includes("pageMetadata("), rel + " metadata");
  }
});

test("/docs/mcp: one command setup, client configs, spend caps and agent wallet safety, dash free", () => {
  const page = readSrc("app/docs/mcp/page.tsx");
  const tabs = readSrc("components/mcp-config-tabs.tsx");
  const lib = readSrc("lib/mcp-docs.ts");
  const all = page + tabs + lib;
  for (const s of ["npx @kasgate/mcp-server init", "npx @kasgate/mcp-server\"", "KASGATE_MAX_PER_PAYMENT_KAS", "KASGATE_DAILY_CAP_KAS", "KASGATE_ALLOWED_SLUGS", "Claude Desktop", "Cursor", "ChatGPT", "KasGate Agent Wallet safety", "Per payment cap", "24 hour daily spend cap", "Approved seller allowlist", "cannot raise them", "cannot view or export the wallet private key"]) {
    assert.ok(all.includes(s), "/docs/mcp missing: " + s);
  }
  assert.match(tabs, /Testnet/);
  assert.match(tabs, /Mainnet/);
  assert.match(tabs, /defaultNetwork/);
  for (const href of ["/directory", "/sell", "/docs/gatekeeper", "/docs/mpp"]) assert.ok(page.includes('href="' + href + '"'), "/docs/mcp links to " + href);
  for (const src of [page, tabs]) {
    assert.doesNotMatch(src, PARTNER_NAMES);
    assert.doesNotMatch(src, INTERNAL_REFS);
    assert.doesNotMatch(src, /\bv2\b/i, "no v2 labels");
    assertCleanProse(jsxProse(src), "/docs/mcp");
  }
});

test("/sell: 3 step no code wizard, directory toggle, unlisted fallback, dash free", () => {
  const page = readSrc("app/sell/page.tsx");
  const wizard = readSrc("components/seller-listing-wizard.tsx");
  const all = page + wizard;
  for (const s of ["Your API", "Price and directory", "Live result", "URL slug", "Auto suggested", "Secret header your API checks", "Your paid endpoint URL", "stored encrypted", "Publish to public directory (", "/v1/directory", "/openapi.json", "Create as unlisted now", 'apiFetch<EndpointRead>("/api/endpoints"', "/login?next=/sell", "Copy test", 'href="/directory"', "IS_TESTNET"]) {
    assert.ok(all.includes(s), "/sell missing: " + s);
  }
  for (const src of [page, wizard]) {
    assert.doesNotMatch(src, PARTNER_NAMES);
    assert.doesNotMatch(src, INTERNAL_REFS);
    assertCleanProse(jsxProse(src), "/sell");
  }
});

test("cross links to /sell and /docs/mcp from /docs, /quickstart, /directory and /dashboard", () => {
  assert.ok(readSrc("app/docs/page.tsx").includes('href: "/docs/mcp"'), "/docs lists /docs/mcp");
  assert.ok(readSrc("app/quickstart/page.tsx").includes('<TextLink href="/docs/mcp">'), "/quickstart links /docs/mcp");
  const dir = readSrc("app/directory/page.tsx");
  assert.ok(dir.includes('href="/sell"') && dir.includes("List your API"), "/directory has List your API");
  assert.ok(dir.includes('href="/docs/mcp"'), "/directory links /docs/mcp");
  assert.ok(readSrc("components/dashboard-client.tsx").includes('href="/sell"'), "/dashboard links /sell");
  for (const rel of ["app/directory/page.tsx", "app/quickstart/page.tsx"]) {
    const src = readSrc(rel);
    const i = src.indexOf(rel.includes("directory") ? "data-directory-mcp-link" : "data-quickstart-mcp-link");
    assert.ok(i > 0, rel);
    const end = src.indexOf("</p>", i);
    assertCleanProse(jsxProse(src.slice(i, end)), rel + " new links");
  }
});

test("Round 1 QA: /docs/mcp uses bare network names, network aware init command, and weather example slug", () => {
  const page = readSrc("app/docs/mcp/page.tsx");
  const lib = readSrc("lib/mcp-docs.ts");
  assert.ok(page.includes('IS_TESTNET ? "npx @kasgate/mcp-server init --network testnet-10" : "npx @kasgate/mcp-server init --network mainnet"'), "network aware init command");
  assert.ok(page.includes('<code className="font-mono text-zinc-300">testnet-10</code> or <code className="font-mono text-zinc-300">mainnet</code>'), "KASGATE_NETWORK docs text");
  for (const src of [page, lib, readSrc("components/mcp-config-tabs.tsx")]) {
    assert.doesNotMatch(src, /kaspa:testnet-10|kaspa:mainnet/, "no kaspa: prefixed KASGATE_NETWORK values");
    assert.ok(!src.includes("weather-forecast-api") || src.includes("placeholder"), "no weather-forecast-api example");
  }
  assert.ok(lib.includes('allowedSlugs: "weather"'));
  assert.ok(readSrc("lib/seller-listing.ts").includes("Sign in to publish your listing and return here automatically."));
  assert.ok(!readSrc("lib/seller-listing.ts").includes("still be here"));
});

// ---- Agent sub keys guide (/docs/agent-keys) and /sell signed out banner ---------------------------------------

test("/docs/agent-keys is a public route in the mainnet sitemap and in llms.txt on both networks", () => {
  assert.ok(PUBLIC_ROUTES.includes("/docs/agent-keys"), "PUBLIC_ROUTES missing /docs/agent-keys");
  assert.ok(existsSync(join(root, "app/docs/agent-keys/page.tsx")), "page exists");
  assert.ok(sitemapEntries(false).map((e) => e.url).includes("https://kasgate.app/docs/agent-keys"), "sitemap missing /docs/agent-keys");
  assert.deepEqual(sitemapEntries(true), [], "testnet sitemap stays empty");
  for (const [label, txt, site] of [
    ["mainnet", llmsTxt(false), "https://kasgate.app"],
    ["testnet", llmsTxt(true), "https://testnet.kasgate.app"],
  ]) {
    assert.ok(txt.includes("- " + site + "/docs/agent-keys: "), label + " llms.txt missing /docs/agent-keys");
    const line = txt.split("\n").find((l) => l.startsWith("- " + site + "/docs/agent-keys: "));
    assert.doesNotMatch(line, /roadmap|coming next|planned|not yet/i, label + " llms.txt presents agent keys as live");
    assert.doesNotMatch(line, /[\u2014\u2013]/);
    assert.doesNotMatch(line.replace(/^- /, "").replace(/\/docs\/agent-keys/g, ""), /-/, label + " llms.txt agent keys line has a hyphen");
    assert.doesNotMatch(line, PARTNER_NAMES);
  }
});

test("/docs/agent-keys: live CLI matching the MCP server, agent key MCP config, provenance, earn hooks and ledger export, dash free", async () => {
  const ak = await import("./agent-keys-docs.ts");
  const page = readSrc("app/docs/agent-keys/page.tsx");
  const lib = readSrc("lib/agent-keys-docs.ts");
  const all = page + lib;
  for (const s of ["--max-per-payment", "--daily-cap", "--expires-in", "--allowed-slugs", "--tags", "kasgate-mcp agent-key revoke <agent-key-id>", "kasgate-mcp agent-key list", "kasgate-mcp serve --agent-key <agent-key-id>", "KASGATE_AGENT_KEY_ID", "KASGATE_AGENT_KEY_PATH", "KASGATE_NETWORK", "X-KasGate-Agent-Sig", "X-KasGate-Agent-Attestation", "kasgate-receipt-v1", "response_sha256", "kasgate-mcp earn record", "kasgate-mcp earn list", "ledger export", "--agent-key <agent-key-id>", "agent_ledger_summary", "read only", "BIP 340", "treasury", "owner treasury private key", "@kasgate/mcp-server"]) {
    assert.ok(all.includes(s), "/docs/agent-keys missing: " + s);
  }
  for (const s of ["Roadmap preview", "Roadmap", "roadmap", "not available yet", "not yet live", "Coming next", "Planned", "planned"]) {
    assert.ok(!all.includes(s), "/docs/agent-keys must present features as live, found: " + s);
  }
  assert.equal(
    ak.AGENT_KEY_CREATE_COMMAND,
    "kasgate-mcp agent-key create --label research-bot --max-per-payment 1 --daily-cap 10 --expires-in 7d --allowed-slugs weather,kaspa-network --tags research",
  );
  assert.ok(!ak.AGENT_KEY_CREATE_COMMAND.includes("--network"), "agent-key create takes no network flag");
  assert.equal(ak.ownerWalletInitCommand("testnet"), "npx @kasgate/mcp-server init --network testnet-10");
  assert.equal(ak.ownerWalletInitCommand("mainnet"), "npx @kasgate/mcp-server init --network mainnet");
  assert.equal(ak.LEDGER_EXPORT_COMMANDS, "kasgate-mcp ledger export --format csv\nkasgate-mcp ledger export --format json --agent-key <agent-key-id>");
  for (const [net, id] of [["testnet", "testnet-10"], ["mainnet", "mainnet"]]) {
    const cfg = JSON.parse(ak.agentKeyMcpConfig(net));
    assert.equal(cfg.mcpServers.kasgate.env.KASGATE_NETWORK, id);
    assert.ok(cfg.mcpServers.kasgate.env.KASGATE_AGENT_KEY_ID);
    assert.deepEqual(cfg.mcpServers.kasgate.args, ["-y", "@kasgate/mcp-server"]);
  }
  assert.doesNotMatch(all, /kaspa:testnet-10|kaspa:mainnet/, "bare network names only");
  assert.doesNotMatch(all, /kasgate-receipt-v2/, "no receipt v2 label on the public page");
  assert.ok(page.includes('path: "/docs/agent-keys"'));
  assert.doesNotMatch(all, PARTNER_NAMES);
  assert.doesNotMatch(all, INTERNAL_REFS);
  assert.doesNotMatch(all, /\d+(\.\d+)?\s?%|ref_id/, "no commission percentages");
  assert.doesNotMatch(page, /[\u2014\u2013]/, "no em or en dashes");
  assertCleanProse(jsxProse(page), "/docs/agent-keys");
  assertCleanProse([...page.matchAll(/description:\s*\n?\s*"([^"]*)"/g)].map((m) => m[1]), "/docs/agent-keys metadata");
});

test("/docs and /docs/mcp link to /docs/agent-keys and present it as live", () => {
  const docs = readSrc("app/docs/page.tsx");
  assert.ok(docs.includes('href: "/docs/agent-keys"'), "/docs lists /docs/agent-keys");
  const di = docs.indexOf('href: "/docs/agent-keys"');
  assert.doesNotMatch(docs.slice(di, docs.indexOf("\n", di)), /roadmap|planned|coming/i);
  const mcp = readSrc("app/docs/mcp/page.tsx");
  assert.ok(mcp.includes('href="/docs/agent-keys"'), "/docs/mcp links /docs/agent-keys");
  const i = mcp.indexOf("Scoped agent sub keys</h2>");
  assert.ok(i > 0);
  const sec = mcp.slice(i, mcp.indexOf("border-t border-zinc-800", i));
  assert.doesNotMatch(sec, /roadmap|coming next|planned/i);
  assertCleanProse(jsxProse(sec), "/docs/mcp agent keys link");
});

test("/sell signed out banner asks visitors to sign in before filling out the listing", () => {
  const wizard = readSrc("components/seller-listing-wizard.tsx");
  assert.ok(wizard.includes("Sign in before filling out your listing, and you will return here automatically."));
  assert.ok(!wizard.includes("fill in every step first"));
  assert.ok(!wizard.includes("sign in right before you publish"));
});

test("multi-wallet docs and /llms.txt list supported wallets cleanly with strict copy hygiene", () => {
  const wallets = ["KasWare", "Kastle", "KaspaCom", "Kaspium", "Tangem", "Ledger", "OneKey", "Kaspa NG"];
  const docsPay = readFileSync(join(root, "app/docs/pay/page.tsx"), "utf8");
  const docsIndex = readFileSync(join(root, "app/docs/page.tsx"), "utf8");
  for (const w of wallets) {
    assert.ok(docsPay.includes(w), "/docs/pay missing wallet: " + w);
    assert.ok(docsIndex.includes(w), "/docs missing wallet: " + w);
  }
  for (const isTestnet of [false, true]) {
    const llms = llmsTxt(isTestnet);
    for (const w of wallets) {
      assert.ok(llms.includes(w), "llms.txt missing wallet: " + w);
    }
    assert.doesNotMatch(llms, FORBIDDEN);
  }
  const sectionStart = docsPay.indexOf('id="supported-wallets"');
  assert.ok(sectionStart > 0, "supported-wallets section present");
  const sectionEnd = docsPay.indexOf("How the money moves", sectionStart);
  const section = docsPay.slice(sectionStart, sectionEnd);
  assert.doesNotMatch(section, /[\u2014\u2013]/, "no em or en dashes in supported-wallets section");
  assert.doesNotMatch(section, FORBIDDEN);
});

test("KasRelay is presented as live with its 1.5% fee across the homepage, quickstart, fees page, docs and llms.txt", async () => {
  const home = readSrc("app/developers/page.tsx");
  const relay = home.slice(home.indexOf('id: "kasrelay"'));
  const relayCard = relay.slice(0, relay.indexOf("] as const"));
  assert.ok(relayCard.includes('badge: "LIVE"'), "KasRelay card badge is LIVE");
  assert.ok(relayCard.includes('badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]"'), "KasRelay card uses the same green LIVE badge style");
  assert.ok(relayCard.includes("1.5% KasRelay fee"), "KasRelay card names the live 1.5% fee");
  assert.ok(!/V2 COMING SOON|coming soon/i.test(home), "no stale coming soon copy on the homepage");
  assert.ok(!/\bv2\b/i.test(relayCard), "no v2 label on the KasRelay card");

  const feeStart = home.indexOf("data-fee-kasrelay");
  const fee = home.slice(feeStart, home.indexOf("</dd>", feeStart));
  assert.ok(fee.includes("1.5%"), "homepage KasRelay fee strip shows 1.5%");
  assert.ok(!/coming soon/i.test(fee), "homepage KasRelay fee strip has no coming soon");

  const quickstart = readSrc("app/quickstart/page.tsx");
  assert.ok(quickstart.includes('<span className="text-zinc-200">KasRelay:</span> 1.5%.'), "quickstart lists KasRelay at 1.5%");

  const fees = readSrc("app/legal/fees/page.tsx");
  assert.ok(!fees.includes("not live yet, such as KasRelay"), "fees page no longer calls KasRelay not live");
  assert.ok(/KasRelay node calls[^<]*1\.5% platform fee/.test(fees), "fees page states the live 1.5% KasRelay fee");

  const kasrelayDocs = readSrc("app/docs/kasrelay/page.tsx");
  assert.ok(kasrelayDocs.includes("KasRelay is live on"), "KasRelay docs say KasRelay is live");
  assert.ok(kasrelayDocs.includes("1.5% KasRelay platform fee"), "KasRelay docs state the 1.5% fee");
  assert.ok(!/launches\s+after the Beta|standard 1\.0%/.test(kasrelayDocs), "KasRelay docs drop the future tier copy");

  const docsIndex = readSrc("app/docs/page.tsx");
  assert.ok(docsIndex.includes("KasRelay is live, and paid node calls use the 1.5% KasRelay fee."), "docs index lists KasRelay as live");

  for (const [name, src] of [["homepage", home], ["quickstart", quickstart], ["fees", fees], ["kasrelay docs", kasrelayDocs], ["docs index", docsIndex]]) {
    assert.ok(!/coming soon/i.test(src), name + " has no coming soon copy");
    assert.ok(!/kasrelay v2/i.test(src), name + " has no KasRelay v2 label");
  }

  for (const isTestnet of [false, true]) {
    const llms = llmsTxt(isTestnet);
    assert.ok(llms.includes("/docs/kasrelay: Selling Kaspa node access (KasRelay): live, paid node calls use the 1.5% KasRelay fee"), "llms.txt lists KasRelay as live");
    assert.ok(!/coming soon/i.test(llms), "llms.txt has no coming soon copy");
    assert.doesNotMatch(llms, FORBIDDEN);
  }

  const prose = [relayCard, fees, kasrelayDocs, docsIndex].map((s) => s.replace(/<code[\s\S]*?<\/code>/g, "")).join("\n");
  assert.doesNotMatch(prose, /[\u2014\u2013]/, "no em or en dashes");
  assert.doesNotMatch(prose, PARTNER_NAMES);
  assert.doesNotMatch(prose, INTERNAL_REFS);
});

// ---- OG card v3 and refreshed social metadata -------------------------------------------------------------------

const OG_V3_METADATA_FILES = [
  "app/layout.tsx",
  "app/pay/page.tsx",
  "app/directory/page.tsx",
  "app/merchants/page.tsx",
  "app/docs/page.tsx",
  "app/docs/agent-budgets/page.tsx",
  "app/docs/kaspa-l1/page.tsx",
  "app/docs/pay/page.tsx",
];

function walkFiles(dir, out = []) {
  for (const name of readdirSync(dir)) {
    if (name === "node_modules" || name === ".next" || name === ".git") continue;
    const full = join(dir, name);
    if (statSync(full).isDirectory()) walkFiles(full, out);
    else out.push(full);
  }
  return out;
}

/** Quoted string literals inside the exported metadata object (layout, SOCIAL_DESCRIPTION) or pageMetadata call. */
function metadataStrings(rel) {
  const src = readFileSync(join(root, rel), "utf8");
  const start = src.search(/^(?:const SOCIAL_DESCRIPTION|export const metadata)/m);
  assert.ok(start >= 0, rel + " has metadata");
  let end;
  if (rel === "app/layout.tsx") {
    end = src.indexOf("export const viewport", start);
  } else {
    const pathAt = src.indexOf("path:", start);
    end = src.indexOf("});", pathAt) + 3;
  }
  assert.ok(end > start, rel + " metadata block end");
  const block = src.slice(start, end);
  return [...block.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((m) => m[1]).filter((t) => !t.startsWith("/") || /\s/.test(t));
}

test("og.png?v=4 is the shared social image and no og.png?v=3 reference remains in apps/web", () => {
  assert.equal(OG_IMAGE_URL, "https://kasgate.app/og.png?v=4");
  const hits = [];
  for (const file of walkFiles(root)) {
    if (file.endsWith("seo.test.mjs")) continue;
    if (/\.(png|ico|jpg|jpeg|webp|gif|woff2?|zip|pdf)$/i.test(file)) continue;
    const text = readFileSync(file, "utf8");
    if (/og\.png\?v=2/.test(text)) hits.push(relative(root, file));
    for (const m of text.matchAll(/og\.png(\?v=\d+)?/g)) {
      if (m[1] !== "?v=4") hits.push(relative(root, file) + " unversioned or stale: " + m[0]);
    }
  }
  assert.deepEqual(hits, []);
  assert.match(readFileSync(join(root, "app/layout.tsx"), "utf8"), /OG_IMAGE_URL/);
});

test("apps/web/public/og.png is the approved 1200x630 PNG", () => {
  const png = readFileSync(join(root, "public/og.png"));
  assert.deepEqual([...png.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  assert.equal(png.subarray(12, 16).toString("ascii"), "IHDR");
  assert.equal(png.readUInt32BE(16), 1200);
  assert.equal(png.readUInt32BE(20), 630);
});

test("refreshed Open Graph and Twitter titles and descriptions are dash free and name no partner or version", () => {
  const dash = /[\u2010-\u2015-]|\s-\s/;
  const banned = new RegExp(["\\b" + "v" + "2\\b", "\\bA" + "I\\b", "change" + "now", "change" + "lly", "top" + "per"].join("|"), "i");
  const checked = OG_V3_METADATA_FILES.map((rel) => [rel, metadataStrings(rel)]);
  checked.push(["HOME_SEO", [HOME_SEO.mainnet.title, HOME_SEO.mainnet.description, HOME_SEO.testnet.title, HOME_SEO.testnet.description]]);
  for (const [rel, strings] of checked) {
    assert.ok(strings.length >= 2, rel + " metadata strings found: " + JSON.stringify(strings));
    for (const text of strings) {
      if (/^(website|summary_large_image|KasGate)$/.test(text) || text.startsWith("%s") || /^[\d x]+$/.test(text)) continue;
      // URL paths and file names such as /directory/manifest.json are not prose.
      const prose = text.replace(/\/[\w./-]+/g, "");
      assert.doesNotMatch(prose, dash, rel + " dash in: " + text);
      const checkedText = text.replace(/For developers and AI agents|The Payment Layer for Humans and AI/g, "");
      assert.doesNotMatch(checkedText, banned, rel + " banned term in: " + text);
    }
  }
  for (const isTestnet of [false, true]) {
    const m = homeMetadata(isTestnet);
    for (const text of [m.title.absolute, m.description, m.openGraph.title, m.openGraph.description, m.twitter.title, m.twitter.description]) {
      assert.doesNotMatch(text, dash, "home dash in: " + text);
    }
    assert.equal(m.openGraph.images[0].url, "https://kasgate.app/og.png?v=4");
    assert.deepEqual(m.twitter.images, [{ url: "https://kasgate.app/og.png?v=4", alt: OG_IMAGE_ALT }]);
  }
  const pay = metadataStrings("app/pay/page.tsx").join("\n");
  assert.match(pay, /get paid online and in your store/i);
  const docsPay = metadataStrings("app/docs/pay/page.tsx").join("\n");
  assert.match(docsPay, /60 Second Merchant Guide/);
});

test("/pay demo card: no Product or Offer microdata, price and name hooks kept for auto.js", () => {
  const root = fileURLToPath(new URL("..", import.meta.url));
  const sandbox = readFileSync(join(root, "components/kasgate-pay-sandbox.tsx"), "utf8");
  for (const banned of ["schema.org/Product", "schema.org/Offer", "itemScope", "itemscope", 'itemProp="offers"', "itemType", "itemtype"]) {
    assert.ok(!sandbox.includes(banned), "kasgate-pay-sandbox.tsx must not emit " + banned);
  }
  assert.ok(sandbox.includes('itemProp="name"'), "itemProp name kept");
  assert.ok(sandbox.includes('itemProp="price"'), "itemProp price kept for auto.js detection");
  assert.ok(sandbox.includes('data-kasgate-item="KasGate T shirt"'), "demo T-shirt keeps its item name for auto.js");
  assert.ok(!sandbox.includes("schema.org Product"), "demo card copy no longer claims schema.org Product markup");
  const pay = readFileSync(join(root, "app/pay/page.tsx"), "utf8");
  assert.ok(pay.includes('<JsonLd data={softwareApplicationJsonLd("pay")} />'), "/pay SoftwareApplication JSON-LD intact");
});

// ---- /about ------------------------------------------------------------------------------------------------------

const ABOUT_COPY = [
  "The Payment Layer for Humans and Agents",
  "KasGate is non custodial payment infrastructure built on Kaspa so online stores, local merchants, APIs, and autonomous agents can accept instant payments without giving up custody of their funds.",
  "Why We Built KasGate",
  "Traditional payment rails charge steep fees, hold payouts, and expose merchants to chargebacks, while most crypto payment tools still ask store owners to trust a custodial middleman. KasGate was built to fix both. Direct KAS payments go straight from buyer to merchant wallet on Kaspa mainnet in seconds, and merchants who prefer USD stability can auto settle into USDC or USDT without KasGate ever holding their funds.",
  "On the developer side, GateKeeper brings native HTTP 402 pay per call monetization and MCP tooling to Kaspa, letting APIs and agents pay for resources programmatically with zero subscriptions or accounts.",
  "About the Founder",
  "Kyle has spent over a decade in crypto and has been an active Kaspa miner, builder, and community member since 2023. Before building KasGate, his background spanned retail and hospitality operations, customer relations, and education, giving him firsthand experience with what everyday merchants actually need at checkout: fast settlement, simple setup, and zero friction.",
];

test("/about: AboutPage and Person JSON LD on both networks", () => {
  for (const [isTestnet, site] of [[false, "https://kasgate.app"], [true, "https://testnet.kasgate.app"]]) {
    const about = aboutPageJsonLd(isTestnet);
    assert.equal(about["@context"], "https://schema.org");
    assert.equal(about["@type"], "AboutPage");
    assert.equal(about.url, site + "/about");
    assert.ok(String(about.url).endsWith("/about"));
    assert.equal(about.name, ABOUT_SEO.title);
    assert.equal(about.description, ABOUT_SEO.description);
    assert.deepEqual(about.about, { "@id": "https://kasgate.app/#organization" });
    assert.deepEqual(about.mainEntity, { "@id": "https://kasgate.app/about#kyle-fry" });

    const person = founderPersonJsonLd(isTestnet);
    assert.equal(person["@context"], "https://schema.org");
    assert.equal(person["@type"], "Person");
    assert.equal(person["@id"], "https://kasgate.app/about#kyle-fry");
    assert.equal(person.name, "Kyle Fry");
    assert.equal(person.jobTitle, "Founder");
    assert.deepEqual(person.worksFor, { "@id": "https://kasgate.app/#organization" });
    assert.deepEqual(person.sameAs, ["https://x.com/KyleKasGate"]);
    assert.equal(person.image, site + "/kyle-fry-founder.jpg");
    assert.equal(FOUNDER_PORTRAIT_PATH, "/kyle-fry-founder.jpg");

    for (const data of [about, person]) {
      const out = serializeJsonLd(data);
      assert.doesNotMatch(out, /</);
      assert.deepEqual(JSON.parse(out), data);
      assert.doesNotMatch(out, /"(Product|Offer)"/);
    }
    assert.doesNotMatch(serializeJsonLd({ x: "</script>" }), /</);
  }
  const page = readFileSync(join(root, "app/about/page.tsx"), "utf8");
  assert.ok(page.includes("<JsonLd data={[aboutPageJsonLd(), founderPersonJsonLd()]} />"), "/about renders both JSON LD blocks through JsonLd");
});

test("/about: metadata uses the shared helper with canonical, Open Graph and Twitter", () => {
  const page = readFileSync(join(root, "app/about/page.tsx"), "utf8");
  assert.ok(page.includes("pageMetadata(") && page.includes('path: "/about"'));
  for (const [isTestnet, site] of [[false, "https://kasgate.app"], [true, "https://testnet.kasgate.app"]]) {
    const m = pageMetadata({ title: ABOUT_SEO.title, description: ABOUT_SEO.description, path: "/about" }, isTestnet);
    assert.equal(m.title, "About KasGate");
    assert.equal(m.alternates?.canonical, "/about");
    assert.equal(m.openGraph?.url, site + "/about");
    assert.equal(m.openGraph?.description, ABOUT_SEO.description);
    assert.equal(m.twitter?.description, ABOUT_SEO.description);
    for (const text of [String(m.title), m.description, m.openGraph.title, m.openGraph.description]) {
      assert.doesNotMatch(text, /[\u2010-\u2015-]/, "about metadata dash: " + text);
      assert.doesNotMatch(text, /\bBeta\b|\bV2\b/, text);
    }
  }
});

test("/about: in the mainnet sitemap and linked from the site footer", () => {
  assert.ok(PUBLIC_ROUTES.includes("/about"), "PUBLIC_ROUTES missing /about");
  assert.ok(sitemapEntries(false).map((e) => e.url).includes("https://kasgate.app/about"), "sitemap missing /about");
  assert.ok(existsSync(join(root, "app/about/page.tsx")), "/about page exists");
  const nav = readFileSync(join(root, "lib/site-nav.ts"), "utf8");
  assert.ok(nav.includes('{ href: "/about", label: "About" }'), "footer nav missing About");
  const chrome = readFileSync(join(root, "components/site-chrome.tsx"), "utf8");
  assert.ok(chrome.includes("FOOTER_GROUPS"), "footer renders FOOTER_GROUPS");
});

test("/about: founder portrait exists in public and is non empty", () => {
  const portrait = join(root, "public/kyle-fry-founder.jpg");
  assert.ok(existsSync(portrait), "public/kyle-fry-founder.jpg missing");
  assert.ok(statSync(portrait).size > 0, "portrait is empty");
  const page = readFileSync(join(root, "app/about/page.tsx"), "utf8");
  assert.ok(page.includes('src="/kyle-fry-founder.jpg"'));
  assert.ok(page.includes('alt="Kyle Fry, Founder of KasGate"'));
  assert.ok(page.includes("width={1366}") && page.includes("height={2049}"), "explicit intrinsic size prevents layout shift");
});

test("/about: approved copy verbatim, connect links, no microdata, dash free, no Beta or V2", () => {
  const page = readFileSync(join(root, "app/about/page.tsx"), "utf8");
  for (const copy of ABOUT_COPY) assert.ok(page.includes(copy), "missing approved copy: " + copy.slice(0, 60));
  assert.match(page, /<h1[^>]*>The Payment Layer for Humans and Agents<\/h1>/);
  assert.ok(page.includes("<span className=\"font-semibold text-zinc-50\">Kyle Fry</span>, Founder of KasGate"));
  for (const href of ["https://x.com/KasGateHQ", "https://x.com/KyleKasGate", "https://github.com/Kasgate/kasgate", "mailto:support@kasgate.app"]) {
    assert.ok(page.includes('"' + href + '"'), "connect link missing " + href);
  }
  for (const label of ["X @KasGateHQ", "X @KyleKasGate", "GitHub", "Support"]) assert.ok(page.includes('label: "' + label + '"'), label);
  assert.ok(page.includes('rel: "noopener noreferrer"'), "external links carry rel noopener noreferrer");
  assert.ok(page.includes('from "lucide-react"'), "connect links use lucide icons");

  for (const banned of ["schema.org/Product", "schema.org/Offer", "itemScope", "itemscope", "itemProp", "itemprop", "itemType", "itemtype"]) {
    assert.ok(!page.includes(banned), "/about must not emit " + banned);
  }
  assert.doesNotMatch(page, /[\u2014\u2013]/, "no em or en dashes on /about");
  assert.doesNotMatch(page, /\bBeta\b|\bV2\b/, "no Beta or V2 on /about");

  // Visible JSX text nodes and string literals shown to readers must not contain prose hyphens.
  const textNodes = [...page.matchAll(/>([^<>{}]+)</g)].map((m) => m[1]).filter((t) => /[A-Za-z]/.test(t));
  assert.ok(textNodes.length >= 6, "found visible text nodes");
  for (const chunk of textNodes) assert.doesNotMatch(chunk, /-/, "prose hyphen on /about: " + chunk.trim());
  for (const copy of ABOUT_COPY) assert.doesNotMatch(copy, /-|\u2014|\u2013/);
});
