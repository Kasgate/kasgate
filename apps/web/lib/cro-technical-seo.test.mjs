import assert from "node:assert/strict";
import test from "node:test";
import { readdirSync, readFileSync } from "node:fs";
import { docsMarkdownResponse } from "./docs-markdown.ts";
import { STORE_ONBOARDING_PATH, merchantCtaHref, onboardingPathFromQuery } from "./store-onboarding.ts";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("store onboarding path helpers preselect the store path and keep dashboard links for signed in merchants", () => {
  assert.equal(STORE_ONBOARDING_PATH, "/onboarding?path=store");
  assert.equal(merchantCtaHref(false, "/dashboard#dash-pay"), "/onboarding?path=store");
  assert.equal(merchantCtaHref(true, "/dashboard#dash-pay"), "/dashboard#dash-pay");
  assert.equal(merchantCtaHref(true, "/dashboard?tab=showcase"), "/dashboard?tab=showcase");
  assert.equal(onboardingPathFromQuery("store"), "store");
  assert.equal(onboardingPathFromQuery("api"), "api");
  assert.equal(onboardingPathFromQuery("API"), "api");
  assert.equal(onboardingPathFromQuery(undefined), "store");
  assert.equal(onboardingPathFromQuery(["api", "store"]), "api");
  assert.equal(onboardingPathFromQuery("anything"), "store");
  const page = src("app/onboarding/page.tsx");
  assert.ok(page.includes("onboardingPathFromQuery((await searchParams).path)"));
  assert.ok(page.includes("initialPath={initialPath}"));
  assert.ok(src("components/onboarding-wizard.tsx").includes("useState<OnboardingPath>(initialPath)"));
});

test("/pay main CTA opens store onboarding and Buy KAS with card sits lower down", () => {
  const pay = src("app/pay/page.tsx");
  assert.ok(pay.includes('<Link href={STORE_ONBOARDING_PATH} className="btn-primary px-5 py-2.5" data-pay-cta="setup">'));
  assert.ok(!pay.includes('href="#pay-embed" className="btn-primary'), "main CTA no longer jumps to the embed");
  assert.ok(pay.includes('id="pay-embed"'), "embed section stays on the page as a secondary option");
  const setup = pay.indexOf("Set up KasGate Pay");
  const buy = pay.indexOf('data-testid="buy-kas-with-card"');
  const surfaces = pay.indexOf("<PaySurfaces");
  assert.ok(setup > 0 && buy > surfaces, "Buy KAS with card renders below the merchant surfaces");
});

test("logged out merchant CTAs route to /onboarding?path=store", () => {
  const merchants = src("app/merchants/page.tsx");
  assert.ok(merchants.includes("merchantCtaHref((await readSessionToken()) !== null, SHOWCASE_DASHBOARD_PATH)"));
  assert.ok(merchants.includes("href={listStoreHref}"));
  const explorer = src("components/merchants-showcase-explorer.tsx");
  assert.ok(explorer.includes("listStoreHref = STORE_ONBOARDING_PATH"));
  assert.ok(!explorer.includes("SHOWCASE_DASHBOARD_PATH"));
  const surfaces = src("components/pay-surfaces.tsx");
  assert.ok(surfaces.includes('cta: "Create a Pay Link"'));
  assert.ok(surfaces.includes("merchantHref = STORE_ONBOARDING_PATH"));
  for (const f of ["app/pay/page.tsx", "app/docs/pay/page.tsx", "app/page.tsx", "app/docs/shopify/page.tsx"]) {
    const s = src(f);
    assert.ok(s.includes('merchantCtaHref(signedIn, "/dashboard#dash-pay")') || s.includes('merchantCtaHref((await readSessionToken()) !== null, "/dashboard#dash-pay")'), f + " picks the destination from the session");
  }
  assert.ok(src("app/docs/shopify/page.tsx").includes("href={merchantHref}"));
  assert.ok(src("app/page.tsx").includes("href={merchantHref}"));
  assert.ok(src("app/docs/pay/page.tsx").includes("<PaySurfaces merchantHref={merchantHref} />"));
});

test("homepage mobile hero says Non Custodial and shows the reassurance strip", () => {
  const home = src("app/page.tsx");
  assert.ok(home.includes('<span className="sm:hidden">Non Custodial Payments &amp; Pay Per Call APIs for Kaspa</span>'));
  assert.ok(home.includes("data-hero-reassurance"));
  assert.ok(home.includes("Accept KAS, USDC, and USDT checkout links"));
  assert.ok(!home.includes("kUSDT checkout links"), "store card no longer mentions kUSDT");
});

test("markdown mirrors send X-Robots-Tag: noindex", async () => {
  const ok = docsMarkdownResponse("# Docs\n");
  assert.equal(ok.status, 200);
  assert.equal(ok.headers.get("content-type"), "text/markdown; charset=utf-8");
  assert.equal(ok.headers.get("x-robots-tag"), "noindex");
  const missing = docsMarkdownResponse(null);
  assert.equal(missing.status, 404);
  assert.equal(missing.headers.get("x-robots-tag"), "noindex");
  assert.ok(src("app/docs.md/route.ts").includes('"X-Robots-Tag": "noindex"'));
  assert.ok(src("app/api/docs-markdown/[slug]/route.ts").includes("docsMarkdownResponse("));
  assert.ok(src("app/api/docs-markdown/route.ts").includes("docsMarkdownResponse("));
});

test("/docs/gatekeeper has a unique title and /docs/private-402 metadata says Testnet 10 only", () => {
  const docsGk = src("app/docs/gatekeeper/page.tsx");
  const gk = src("app/gatekeeper/page.tsx");
  assert.ok(docsGk.includes('title: "GateKeeper Developer Guide"'));
  assert.ok(!gk.includes('title: "GateKeeper Developer Guide"'));
  const p402 = src("app/docs/private-402/page.tsx");
  const meta = p402.slice(p402.indexOf("export const metadata"), p402.indexOf("});", p402.indexOf("export const metadata")));
  assert.ok(meta.includes("Private 402 (Testnet 10 only)"));
  assert.ok(meta.includes("Testnet 10 only"));
  assert.ok(!meta.includes("Mainnet Beta"));
  assert.ok(!meta.includes("Kaspa mainnet"));
});

test("new CRO and SEO copy is dash free", () => {
  const home = src("app/page.tsx");
  const mobile = /<span className="sm:hidden">([^<]*)<\/span>/.exec(home)[1];
  const strip = /data-hero-reassurance="">\s*([^<]*?)\s*<\/p>/.exec(home)[1];
  for (const text of [mobile, strip, "Accept KAS, USDC & USDT"]) {
    assert.doesNotMatch(text, /[\u2013\u2014-]/, text);
    assert.doesNotMatch(text, /\bV2\b/i, text);
  }
});

test("gatekeeper snippets, public L1 paths, and Node 20 test paths stay clean", () => {
  const gk = src("app/gatekeeper/page.tsx");
  assert.ok(!gk.includes("$${"), "gatekeeper page has no stray dollar before an interpolation");
  assert.ok(gk.includes('/p/gatekeeper/l1/address/${IS_TESTNET ? "kaspatest" : "kaspa"}:qq...'));
  assert.ok(gk.includes('"KASGATE_NETWORK": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}"'));
  assert.ok(gk.includes('/path/to/${IS_TESTNET ? "testnet-" : ""}buyer.key'));

  const webRoot = new URL("../", import.meta.url);
  const hits = [];
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === "node_modules" || entry.name === ".next") continue;
      const full = new URL(entry.name + (entry.isDirectory() ? "/" : ""), dir);
      if (entry.isDirectory()) walk(full);
      else if (/\.(tsx?|mjs|jsx?|md|json)$/.test(entry.name) && readFileSync(full, "utf8").includes("/v1/gatekeeper/" + "l1/")) hits.push(full.pathname);
    }
  };
  walk(webRoot);
  assert.deepEqual(hits, [], "no legacy gatekeeper l1 v1 references remain under apps/web");

  const libDir = new URL("./", import.meta.url);
  const dirnameHits = readdirSync(libDir)
    .filter((name) => name.endsWith(".test.mjs"))
    .filter((name) => readFileSync(new URL(name, libDir), "utf8").includes("import.meta." + "dirname"));
  assert.deepEqual(dirnameHits, [], "lib tests avoid the Node 20.11 dirname property for Node 20.0 compatibility");
});
