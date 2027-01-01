import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";

const src = (p) => readFileSync(new URL("../" + p, import.meta.url), "utf8");
const tsx = new URL("../node_modules/.bin/tsx", import.meta.url).pathname;
const cwd = new URL("..", import.meta.url).pathname;

function run(code, env = {}) {
  const e = { ...process.env, ...env };
  for (const [k, v] of Object.entries(env)) if (v === undefined) delete e[k];
  const out = spawnSync(tsx, ["--input-type=module", "-e", code], { cwd, env: e, encoding: "utf8" });
  assert.equal(out.status, 0, out.stderr);
  return out.stdout.trim();
}

test("demo gate: enabled on testnet-10 only; a runtime KASPA_NETWORK of mainnet disables it; unknown values fail closed", () => {
  const code = 'import * as gate from "./lib/demo-gate.ts"; const { demoFlowsEnabled } = { ...gate, ...(gate.default ?? {}) }; console.log(JSON.stringify([demoFlowsEnabled("kaspa:testnet-10"), demoFlowsEnabled("kaspa:mainnet"), demoFlowsEnabled("kaspa:testnet-10", "kaspa:mainnet"), demoFlowsEnabled("kaspa:testnet-10", "mainnet"), demoFlowsEnabled("kaspa:mainnet", "kaspa:testnet-10"), demoFlowsEnabled("kaspa:testnet-10", ""), demoFlowsEnabled("kaspa:testnet-10", "kaspa:testnet-10"), demoFlowsEnabled("kaspa:testnet-10", "garbage")]))';
  assert.deepEqual(JSON.parse(run(code)), [true, false, false, false, false, true, true, false]);
});

test("demo gate: server check follows the build network", () => {
  const code = 'import * as gate from "./lib/demo-gate.ts"; const { serverDemoFlowsEnabled } = { ...gate, ...(gate.default ?? {}) }; console.log(serverDemoFlowsEnabled())';
  assert.equal(run(code, { NEXT_PUBLIC_KASPA_NETWORK: "kaspa:mainnet", KASPA_NETWORK: undefined }), "false");
  assert.equal(run(code, { NEXT_PUBLIC_KASPA_NETWORK: "kaspa:mainnet", KASPA_NETWORK: "kaspa:testnet-10" }), "false");
  assert.equal(run(code, { NEXT_PUBLIC_KASPA_NETWORK: "kaspa:testnet-10", KASPA_NETWORK: undefined }), "true");
  assert.equal(run(code, { NEXT_PUBLIC_KASPA_NETWORK: undefined, KASPA_NETWORK: undefined }), "true");
  assert.equal(run(code, { NEXT_PUBLIC_KASPA_NETWORK: "kaspa:testnet-10", KASPA_NETWORK: "kaspa:mainnet" }), "false");
});

test("demo API routes refuse demo and simulated triggers on mainnet before touching the gateway", () => {
  const sessions = src("app/api/pay/sessions/route.ts");
  assert.match(sessions, /checked\.value\.demo === true && !serverDemoFlowsEnabled\(\)\) return payError\(DEMO_DISABLED_MESSAGE, 403, DEMO_DISABLED_CODE\)/);
  const confirm = src("app/api/pay/sessions/[sessionId]/confirm/route.ts");
  assert.match(confirm, /"sandbox_simulate" in checked\.value && !serverDemoFlowsEnabled\(\)\) return payError\(DEMO_DISABLED_MESSAGE, 403, DEMO_DISABLED_CODE\)/);
  const refund = src("app/api/pay/orders/[sessionId]/refunds/[refundId]/confirm/route.ts");
  assert.match(refund, /probe\?\.sandbox_simulate === true && !serverDemoFlowsEnabled\(\)\)/);
  assert.match(refund, /return opsError\(DEMO_DISABLED_MESSAGE, 403, DEMO_DISABLED_CODE\)/);
  assert.ok(refund.indexOf("serverDemoFlowsEnabled()") < refund.indexOf("requireSession(request)"), "mainnet refund check runs before auth");
  const demoProxy = src("lib/server/pay-stablecoin-demo.ts");
  assert.match(demoProxy, /if \(!serverDemoFlowsEnabled\(\)\) return \{ ok: false, response: demoDisabledResponse\(\) \}/);
  assert.ok(demoProxy.indexOf("serverDemoFlowsEnabled()") < demoProxy.indexOf("checkSameOrigin(request)"), "mainnet check runs first");
  assert.match(src("app/api/pay/demo/stablecoin/config/route.ts"), /if \(!serverDemoFlowsEnabled\(\)\) return demoDisabledResponse\(\)/);
  const gate = src("lib/demo-gate.ts");
  assert.ok(gate.includes("status: 404"));
});

test("home, /pay and refund payout UI keep demos on testnet-10 and drop them on mainnet", () => {
  const home = src("app/developers/page.tsx");
  assert.ok(!src("app/page.tsx").includes("Try demo"));
  assert.doesNotMatch(src("app/page.tsx"), /<TryItNow/);
  assert.ok(home.includes('cta: "Explore GateKeeper →"'));
  assert.ok(home.includes('cta: "Explore KasGate Pay →"'));
  assert.ok(!home.includes("Try demo"), "homepage has no Try demo CTA");
  assert.match(home, /\{IS_TESTNET && \(\s*<section id="try-it-now"/);
  const pay = src("app/pay/page.tsx");
  assert.match(pay, /\{IS_TESTNET \? \(\s*<a href="#pay-store"[\s\S]*?Open the sandbox store/);
  assert.match(pay, /\{IS_TESTNET \? \(\s*<div className="mt-12">\s*<KasGatePaySandbox \/>/);
  assert.ok(pay.includes("<MainnetIntegration />"));
  assert.ok(pay.includes('data-pay-cta="setup"'));
  assert.ok(pay.includes('<Link href={STORE_ONBOARDING_PATH} className="btn-primary px-5 py-2.5" data-pay-cta="setup">'));
  const ops = src("components/pay-ops-panel.tsx");
  assert.ok(ops.includes("const sandboxAllowedForPayout = IS_TESTNET && (order.demo === true || payoutAsset !== \"KAS\");"));
});

test("auto.js stays live-only on kaspa:mainnet (no demo checkout, no local simulation)", () => {
  const auto = src("lib/kasgate-pay-auto-js.ts");
  assert.ok(auto.includes('var wantDemo = !IS_MAINNET && (typeof opts.demo === "boolean" ? opts.demo : config.demo);'));
  assert.ok(src("app/pay/v1/auto.js/route.ts").includes("kasgatePayAutoJs(KASPA_NETWORK,"));
});

test("mainnet build drops the testnet guide links from header, mobile menu and footer; /beta redirects", () => {
  const nav = src("lib/site-nav.ts");
  assert.ok(nav.includes("links.filter((link) => link.href !== TESTNET_GUIDE_HREF)"));
  assert.ok(nav.includes("export const PRIMARY_NAV: readonly NavLink[] = forNetwork(PRIMARY_NAV_ALL);"));
  assert.ok(nav.includes("export const DEVELOPERS_NAV: readonly NavLink[] = forNetwork(DEVELOPERS_NAV_ALL);"));
  assert.match(src("app/beta/page.tsx"), /if \(!IS_TESTNET\) redirect\("\/quickstart"\)/);
  assert.match(src("app/layout.tsx"), /\{IS_TESTNET \? <BetaBanner \/> : null\}/);
  assert.ok(src("components/site-chrome.tsx").includes('IS_TESTNET ? "Kaspa testnet-10" : "Live on Kaspa mainnet"'));
});

test("networkSample rewrites docs samples for mainnet and leaves testnet-10 samples unchanged", () => {
  const sample = JSON.stringify('# Try\ncurl https://testnet.kasgate.app/x\n"network": "kaspa:testnet-10",\n"payTo": "kaspatest:...",\ndata-mode="testnet"\n--network testnet-10\n/path/to/testnet-buyer.key');
  const code = 'import * as copy from "./lib/network-copy.ts"; const { networkSample } = { ...copy, ...(copy.default ?? {}) }; const s = ' + sample + '; console.log(JSON.stringify([networkSample(s, true), networkSample(s, false)]))';
  const [t, m] = JSON.parse(run(code));
  assert.equal(t, JSON.parse(sample));
  assert.ok(!/testnet|kaspatest/i.test(m), m);
  assert.ok(m.includes("https://kasgate.app/x") && m.includes('"network": "kaspa:mainnet"') && m.includes('"payTo": "kaspa:..."') && m.includes('data-mode="mainnet"') && m.includes("--network mainnet"));
});

test("mainnet copy: testnet-only wording on the key pages sits behind IS_TESTNET", () => {
  const docs = src("app/docs/page.tsx");
  assert.ok(docs.includes("KasGate runs on Kaspa mainnet with real KAS."));
  const qs = src("app/quickstart/page.tsx");
  assert.ok(qs.includes('IS_TESTNET ? "Testnet 10" : "Mainnet"'));
  assert.ok(qs.includes("Fund your buyer wallet with KAS"));
  assert.ok(qs.includes('{IS_TESTNET ? <CodeBlock title="shell" code={CURL_DEMO} /> : null}'));
  const gk = src("app/gatekeeper/page.tsx");
  assert.ok(!/body: "[^"]*\{IS_TESTNET/.test(gk), "gatekeeper bodies must interpolate, not print the expression");
});
