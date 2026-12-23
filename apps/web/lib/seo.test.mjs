import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import {
  HOME_SEO,
  OG_IMAGE_URL,
  PRIVATE_PATHS,
  PUBLIC_ROUTES,
  homeMetadata,
  llmsTxt,
  organizationJsonLd,
  pageMetadata,
  robotsRules,
  rootNetworkMetadata,
  serializeJsonLd,
  sitemapEntries,
  softwareApplicationJsonLd,
  webSiteJsonLd,
} from "./seo.ts";

const root = fileURLToPath(new URL("..", import.meta.url));
const FORBIDDEN = new RegExp(["change" + "now", "change" + "lly", "0" + "\\.4\\s?%", "small " + "flat minimum"].join("|"), "i");

// ---- /llms.txt ---------------------------------------------------------------------------------------------------

test("llms.txt mainnet: states Mainnet Beta is live and covers KasGate Pay and GateKeeper", () => {
  const txt = llmsTxt(false);
  for (const fact of [
    "KasGate Mainnet Beta is LIVE on kaspa:mainnet",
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
    "0% on-chain protocol fee",
    "locked quotes include conversion, network, and swap liquidity partner costs",
    "HTTP 402 Payment Required",
    "1.0%",
    "direct L1",
    "20 KAS",
    "prepaid vaults",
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

test("llms.txt testnet: labels the TN10 sandbox and points to live Mainnet Beta", () => {
  const txt = llmsTxt(true);
  for (const fact of ["kaspa:testnet-10", "sandbox", "https://testnet.kasgate.app", "https://gw-testnet.kasgate.app", "Mainnet Beta is live", "https://kasgate.app"]) {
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
  const excluded = ["/dashboard", "/login", "/onboarding", "/beta", "/pay/[slug]", "/pay/receipt/[sessionId]", "/pos"];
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
  assert.doesNotMatch(mpp, /\bv2\b/i);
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
  assert.equal(OG_IMAGE_URL, "https://kasgate.app/og.png?v=2");
  assert.deepEqual(m.openGraph?.images, [{ url: OG_IMAGE_URL, width: 1200, height: 630, alt: m.openGraph.images[0].alt }]);
  assert.equal(m.twitter?.card, "summary_large_image");
  assert.equal(m.twitter?.title, "Quickstart");
  assert.equal(m.twitter?.description, "Desc");
  assert.deepEqual(m.twitter?.images, [OG_IMAGE_URL]);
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

test("/docs uses social title 'KasGate Docs'; /pay descriptions mention 1-line HTML checkout and stablecoin settlement", () => {
  const docs = readFileSync(join(root, "app/docs/page.tsx"), "utf8");
  assert.match(docs, /title: "Docs", socialTitle: "KasGate Docs"/);
  const pay = readFileSync(join(root, "app/pay/page.tsx"), "utf8");
  const descs = [...pay.matchAll(/description:\s*"([^"]+)"/g)].map((x) => x[1]);
  assert.equal(descs.length, 2);
  for (const d of descs) {
    for (const s of ["1-line HTML checkout", "non-custodial USDC/USDT stablecoin settlement", "zero KAS volatility"]) assert.ok(d.includes(s), d);
    assert.doesNotMatch(d, FORBIDDEN);
  }
});

test("homepage metadata covers KasGate Pay and GateKeeper, no outdated fee copy", () => {
  for (const isTestnet of [false, true]) {
    const m = homeMetadata(isTestnet);
    const title = m.title.absolute;
    for (const s of ["KasGate Pay", "GateKeeper", "HTTP 402"]) assert.ok(title.includes(s), title);
    for (const s of ["non-custodial $KAS checkout", "Direct KAS", "USDC/USDT stablecoin settlement", "HTTP 402 pay-per-call APIs"]) assert.ok(m.description.includes(s), m.description);
    assert.equal(m.alternates?.canonical, "/");
    assert.equal(m.openGraph?.url, isTestnet ? "https://testnet.kasgate.app" : "https://kasgate.app");
    assert.doesNotMatch(title + m.description, FORBIDDEN);
  }
  assert.match(HOME_SEO.mainnet.description, /Kaspa mainnet/);
  assert.match(HOME_SEO.testnet.description, /Testnet-10/);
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
  const org = organizationJsonLd();
  assert.equal(org["@type"], "Organization");
  assert.equal(org.name, "KasGate");
  assert.equal(org.url, "https://kasgate.app");
  assert.equal(org.logo, "https://kasgate.app/icon-192.png");
  assert.deepEqual(org.sameAs, ["https://x.com/KasGateHQ", "https://github.com/Kasgate/kasgate"]);
  assert.equal(webSiteJsonLd(false).url, "https://kasgate.app");
  assert.equal(webSiteJsonLd(true).url, "https://testnet.kasgate.app");
  assert.equal(webSiteJsonLd(false)["@type"], "WebSite");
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
