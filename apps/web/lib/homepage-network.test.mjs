import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

function networkFor(value) {
  const env = { ...process.env };
  delete env.NEXT_PUBLIC_KASPA_NETWORK;
  if (value !== undefined) env.NEXT_PUBLIC_KASPA_NETWORK = value;
  const out = spawnSync(
    new URL("../node_modules/.bin/tsx", import.meta.url).pathname,
    ["--input-type=module", "-e", 'import c from "./lib/config.ts"; console.log(JSON.stringify({ n: c.KASPA_NETWORK, t: c.IS_TESTNET }));'],
    { cwd: new URL("..", import.meta.url), env, encoding: "utf8" },
  );
  assert.equal(out.status, 0, out.stderr);
  return JSON.parse(out.stdout.trim());
}

test("NEXT_PUBLIC_KASPA_NETWORK: mainnet forms normalise to mainnet, testnet-10 forms and the default stay testnet", () => {
  for (const v of ["mainnet", "kaspa:mainnet", " MAINNET "]) assert.deepEqual(networkFor(v), { n: "kaspa:mainnet", t: false }, v);
  for (const v of [undefined, "testnet-10", "kaspa:testnet-10"]) assert.deepEqual(networkFor(v), { n: "kaspa:testnet-10", t: true }, String(v));
});

test("homepage: the hero store CTA reads Accept KAS, USDC & USDT and opens store onboarding on both networks", () => {
  const home = src("app/page.tsx");
  const hero = home.slice(home.indexOf("data-home-hero"), home.indexOf("data-product-cards"));
  assert.match(hero, /<Link href="\/onboarding\?path=store"[^>]*data-hero-cta="store">\s*Accept KAS, USDC &amp; USDT\s*<\/Link>/);
  assert.ok(!hero.includes('href="#try-it-now"'), "hero no longer leads with the testnet demo anchor");
  assert.ok(hero.includes("Non custodial · No monthly fees · No crypto wallet needed"), "reassurance strip under the hero buttons");
  assert.ok(hero.includes('<Link href="/onboarding" className="btn-secondary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto" data-hero-cta="monetize">'));
  // Same button classes on both networks, and no duplicate "Get Started" in the hero.
  assert.ok(hero.includes('className="btn-primary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto" data-hero-cta="store"'));
  assert.ok(!hero.includes("Get Started"));
  assert.ok(hero.includes("data-hero-powered-by"));
});

test("homepage: the free-trial demo card and its testnet-10 explorer link render on testnet-10 only", () => {
  const home = src("app/page.tsx");
  assert.match(home, /\{IS_TESTNET && \(\s*<section id="try-it-now"/);
  assert.ok(!home.includes("testnet-10 explorer"));
  assert.ok(!/1b5f2c0f/.test(home));
  const card = src("components/try-it-now.tsx");
  assert.ok(card.includes("Try it now, no wallet") && card.includes("See a real settlement on the testnet-10 explorer"));
});

test("USDC on Base checkout copy names the live fixed-rate quoted spread, never a hardcoded 2% cap", () => {
  for (const p of ["lib/kasgate-pay-auto-js.ts", "components/stablecoin-views.tsx"]) {
    const s = src(p);
    assert.ok(!s.includes("at most 2%") && !/max \{SWAP_SPREAD_BUFFER_BPS/.test(s), p);
  }
  const auto = src("lib/kasgate-pay-auto-js.ts");
  assert.ok(auto.includes('bps === null ? "Set by the live fixed-rate quote"'));
  assert.ok(auto.includes("the swap spread from the live fixed-rate quote is inside output 1"));
});

test("dashboard endpoint cards can shrink below their content width on narrow screens", () => {
  const panel = src("components/endpoints-panel.tsx");
  assert.ok(panel.includes('<ul className="grid grid-cols-[minmax(0,1fr)] gap-3">'));
  assert.ok(panel.includes('<li key={endpoint.id} className="card min-w-0 p-4">'));
});
