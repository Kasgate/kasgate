import assert from "node:assert/strict";
import test from "node:test";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import config from "../next.config.ts";
import { llmsTxt, homeMetadata, rootNetworkMetadata } from "./seo.ts";
import { getDocMarkdown, llmsFullTxt, DOC_SLUGS } from "./docs-markdown.ts";
import { PUBLIC_EDGE_CACHE, PRIVATE_CACHE, PUBLIC_PAGES, SESSION_DEPENDENT_PAGES } from "./edge-cache.ts";

const require = createRequire(import.meta.url);
const { getPathMatch } = require("next/dist/shared/lib/router/utils/path-match.js");
const { matchHas } = require("next/dist/shared/lib/router/utils/prepare-destination.js");
const root = fileURLToPath(new URL("..", import.meta.url));

// Preserve legacy URLs, anchors and internal attributes. These are identifiers, not public wording.
function withoutIdentifiers(text) {
  return text
    .replace(/\/(?:docs\/)?beta(?![\w-])/g, "")
    .replace(/\bid:\s*["']beta["']/g, "")
    .replace(/\b(?:data-kasgate-beta-caps|data-beta-banner-dismissed|data-beta-caps|beta-banner)\b/g, "")
    .replace(/["']@\/(?:lib\/beta|components\/beta-banner)["']/g, "");
}

function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) walk(full, out);
    else if (/\.(tsx?|jsx?|mdx?|html|txt|css)$/.test(name) && !/\.test\./.test(name)) out.push(full);
  }
  return out;
}

test("public copy sources contain no Beta wording", () => {
  const failures = [];
  const files = ["app", "components", "lib", "public"].flatMap((dir) => walk(join(root, dir)));
  assert.ok(files.length > 0);
  for (const file of files) {
    readFileSync(file, "utf8").split("\n").forEach((line, index) => {
      if (/\bbeta\b/i.test(withoutIdentifiers(line))) {
        failures.push(relative(root, file) + ":" + (index + 1) + ": " + line.trim());
      }
    });
  }
  assert.deepEqual(failures, []);
  assert.match(withoutIdentifiers("KasGate Mainnet Beta"), /\bbeta\b/i);
  assert.match(withoutIdentifiers('<Link href="/beta">Beta Guide</Link>'), /\bbeta\b/i);
});

test("both networks: discovery text, metadata and Markdown docs contain no Beta wording", () => {
  for (const isTestnet of [true, false]) {
    const outputs = [
      ["llms.txt", llmsTxt(isTestnet)],
      ["llms-full.txt", llmsFullTxt(isTestnet)],
      ["home metadata", JSON.stringify(homeMetadata(isTestnet))],
      ["root metadata", JSON.stringify(rootNetworkMetadata(isTestnet))],
      ["/docs", getDocMarkdown("/docs", isTestnet)],
      ...DOC_SLUGS.map((slug) => ["/docs/" + slug, getDocMarkdown("/docs/" + slug, isTestnet)]),
    ];
    for (const [label, output] of outputs) {
      assert.equal(typeof output, "string", label);
      assert.doesNotMatch(withoutIdentifiers(output), /\bbeta\b/i, label);
    }
  }
});

async function cacheFor(path, headers = {}) {
  const rules = await (config.headers ? config : config.default).headers();
  let value;
  for (const rule of rules) {
    const cache = rule.headers.find((h) => h.key.toLowerCase() === "cache-control");
    if (!cache) continue;
    if (getPathMatch(rule.source)(path) && matchHas({ headers }, {}, rule.has, rule.missing)) {
      value = cache.value;
    }
  }
  return value;
}

const shared = (value) => Boolean(value && /(?:^|,)\s*(?:public|s-maxage)(?:=|,|$)/i.test(value));

test("public pages and discovery resources receive edge cache headers", async () => {
  for (const path of [
    "/", "/about", "/contact", "/directory", "/gatekeeper", "/merchants", "/pay", "/quickstart", "/sell",
    "/docs", ...DOC_SLUGS.map((s) => "/docs/" + s), "/legal", "/legal/fees", "/legal/terms",
  ]) {
    assert.equal(await cacheFor(path), PUBLIC_EDGE_CACHE, path);
  }
  for (const path of [
    "/.well-known/ai-catalog.json", "/.well-known/mcp/server-card.json", "/pay/v1/auto.js",
    "/llms.txt", "/llms-full.txt", "/docs.md", ...DOC_SLUGS.map((s) => "/docs/" + s + ".md"),
    "/robots.txt", "/sitemap.xml",
  ]) {
    assert.match((await cacheFor(path)) ?? "", /^public, .*s-maxage=\d+/, path);
  }
});

test("personalized and unknown paths never receive shared cache headers", async () => {
  for (const path of [
    "/dashboard", "/dashboard/settings", "/login", "/login/callback", "/signup", "/auth/callback",
    "/onboarding", "/onboarding/assistant", "/onboarding/assistant/example",
    "/pay/example", "/pay/receipt/example", "/pay/v1", "/pay/v1/qr.js", "/pay/v1/auto.js/extra",
    "/pos", "/pos/example", "/api", "/api/session", "/api/auth/verify", "/api/pay/sessions",
    "/go/buy-kas", "/go/sell-kas", "/prepaid/refunds", "/docs/unknown", "/docs/unknown.md",
  ]) {
    assert.equal(shared(await cacheFor(path)), false, path);
  }
  for (const path of ["/dashboard", "/login", "/onboarding", "/pay/example", "/pos", "/go/buy-kas"]) {
    assert.equal(await cacheFor(path), PRIVATE_CACHE, path);
  }
});

const src = (path) => readFileSync(join(root, path), "utf8");

test("session dependent pages and client navigation are private for those requests", async () => {
  for (const path of SESSION_DEPENDENT_PAGES) {
    assert.equal(await cacheFor(path, { cookie: "kg_session=kgs_exampleexampleexample" }), PRIVATE_CACHE, path);
  }
  for (const path of PUBLIC_PAGES) {
    assert.equal(await cacheFor(path, { rsc: "1" }), PRIVATE_CACHE, path);
    assert.equal(shared(await cacheFor(path, { authorization: "Bearer example" })), false, path);
  }
  // Every public page that reads the session must be in the conditional list.
  for (const path of PUBLIC_PAGES) {
    const file = path === "/" ? "app/page.tsx" : "app" + path + "/page.tsx";
    assert.equal(src(file).includes("readSessionToken"), SESSION_DEPENDENT_PAGES.includes(path), file);
  }
});

for (const [network, isTestnet, wording] of [
  ["Testnet 10", true, "Settles on Kaspa L1 at any price. Below 20 KAS, buyers may pay from a prepaid vault."],
  ["Mainnet", false, "Settles on Kaspa L1 at any price."],
]) {
  test(network + ": dashboard endpoints describe the available settlement options", () => {
    const panel = src("components/endpoints-panel.tsx");
    const start = panel.indexOf("const SETTLEMENT_DESCRIPTION = ");
    const end = panel.indexOf(";", start);
    assert.ok(start >= 0 && end > start);
    const expression = panel.slice(start + "const SETTLEMENT_DESCRIPTION = ".length, end);
    assert.equal(new Function("IS_TESTNET", "return (" + expression + ");")(isTestnet), wording);
    assert.ok(panel.includes('import { IS_TESTNET } from "@/lib/config";'));
    const perQuote = panel.split(/\n/).find((line) => line.includes('data-settlement-route="per-quote"'));
    assert.ok(perQuote?.includes("title={SETTLEMENT_DESCRIPTION}"));
    assert.equal(panel.split("title={SETTLEMENT_DESCRIPTION}").length - 1, 2);
    assert.ok(panel.includes('{SETTLEMENT_DESCRIPTION}{" "}'));
    assert.ok(panel.includes('href="/legal/fees#gatekeeper"'));
    assert.doesNotMatch(panel, /Under 20 KAS|20 KAS or more|Vault-batched|settled in batches/);
  });
}
