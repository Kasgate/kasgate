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
  ["Testnet 10", true, "Settles on Kaspa L1 from the 0.6 KAS minimum. Below 20 KAS, buyers may pay from a prepaid vault."],
  ["Mainnet", false, "Settles on Kaspa L1 from the 0.6 KAS minimum."],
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


const sessionCookies = [
  ["duplicated", "kg_session=; kg_session=kgs_exampleexampleexample"],
  ["empty", "kg_session="],
  ["without equals", "kg_session"],
  ["middle", "a=1; kg_session=kgs_exampleexampleexample; b=2"],
  ["last", "a=1; b=2; kg_session=kgs_exampleexampleexample"],
  ["reversed duplicates", "kg_session=kgs_exampleexampleexample; kg_session="],
];
const routerHeaders = [
  ["RSC", "1"],
  ["Next-Router-Prefetch", "1"],
  ["Next-Router-State-Tree", "test"],
  ["Next-Url", "/about"],
];

test("all session cookie occurrences and client router headers prevent shared caching", async () => {
  for (const path of SESSION_DEPENDENT_PAGES) {
    for (const [label, cookie] of sessionCookies) {
      assert.equal(await cacheFor(path, { cookie }), PRIVATE_CACHE, path + " " + label);
    }
    assert.equal(await cacheFor(path, { cookie: "a=1; b=2" }), PUBLIC_EDGE_CACHE, path);
  }
  for (const path of PUBLIC_PAGES) {
    for (const [header, value] of routerHeaders) {
      assert.equal(await cacheFor(path, { [header.toLowerCase()]: value }), PRIVATE_CACHE, path + " " + header);
    }
  }
});

test("final responses enforce private caching for sessions, router requests and errors", async () => {
  const http = require("node:http");
  const { register } = await import("../instrumentation.ts");
  const previous = process.env.NEXT_RUNTIME;
  process.env.NEXT_RUNTIME = "nodejs";
  await register();
  if (previous === undefined) delete process.env.NEXT_RUNTIME;
  else process.env.NEXT_RUNTIME = previous;

  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://localhost");
    const status = Number(url.searchParams.get("status") ?? "200");
    if (url.pathname.startsWith("/api/")) {
      const value = url.pathname === "/api/kas-price"
        ? "public, max-age=60, stale-while-revalidate=120"
        : url.pathname === "/api/covenants/params" ? "public, max-age=60" : "no-store";
      res.writeHead(status, { "Cache-Control": value });
      res.end();
      return;
    }
    const mode = url.searchParams.get("mode");
    const headers = { "Content-Type": "text/html", "Cache-Control": PUBLIC_EDGE_CACHE };
    if (mode === "object") res.writeHead(status, headers);
    else if (mode === "array") res.writeHead(status, "Custom", ["Content-Type", "text/html", "Cache-Control", PUBLIC_EDGE_CACHE]);
    else {
      res.statusCode = status;
      for (const [name, value] of Object.entries(headers)) res.setHeader(name, value);
    }
    res.end(JSON.stringify({ prefetch: req.headers["next-router-prefetch"] ?? null }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const origin = "http://127.0.0.1:" + server.address().port;
    const request = async (path, headers = {}) => {
      const response = await fetch(origin + path, { headers });
      return { cache: response.headers.get("cache-control"), body: await response.text() };
    };
    for (const path of SESSION_DEPENDENT_PAGES) {
      assert.equal((await request(path)).cache, PUBLIC_EDGE_CACHE, path);
      for (const [label, cookie] of sessionCookies) {
        assert.equal((await request(path, { cookie })).cache, PRIVATE_CACHE, path + " " + label);
      }
    }
    for (const mode of ["implicit", "object", "array"]) {
      for (const status of [301, 304, 400, 404, 500, 503]) {
        const result = await request("/docs/mcp?status=" + status + "&mode=" + mode);
        assert.equal(result.cache, PRIVATE_CACHE, status + " " + mode);
      }
      assert.equal((await request("/docs/mcp?mode=" + mode)).cache, PUBLIC_EDGE_CACHE);
    }
    for (const [header, value] of routerHeaders) {
      assert.equal((await request("/", { [header]: value })).cache, PRIVATE_CACHE, header);
    }
    const prefetch = await request("/", { "Next-Router-Prefetch": "1" });
    assert.equal(JSON.parse(prefetch.body).prefetch, null);
    const normalPrefetch = await request("/", { RSC: "1", "Next-Router-Prefetch": "1" });
    assert.equal(JSON.parse(normalPrefetch.body).prefetch, "1");

    for (const status of [200, 503]) {
      assert.equal((await request("/api/kas-price?status=" + status)).cache, "public, max-age=60, stale-while-revalidate=120");
      assert.equal((await request("/api/covenants/params?status=" + status, { cookie: "kg_session=" })).cache, "public, max-age=60");
    }
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});

for (const [network, isTestnet, vault] of [
  ["Testnet 10", true, " · 0.41 KAS min vault close"],
  ["Mainnet", false, ""],
]) {
  test(network + ": homepage fee details show the applicable settlement minimum and vault text", () => {
    const home = src("app/developers/page.tsx");
    const start = home.indexOf('data-fee="gatekeeper"');
    const end = home.indexOf('data-fee="kasrelay"', start);
    assert.ok(start >= 0 && end > start);
    assert.ok(home.slice(start, end).includes(">Direct L1 from the 0.6 KAS minimum</dd>"));
    assert.doesNotMatch(home, /Direct L1 from 20 KAS/);

    const footnoteStart = home.indexOf("data-fee-footnote");
    const footnote = home.slice(footnoteStart, home.indexOf("</p>", footnoteStart));
    assert.ok(footnoteStart >= 0);
    const condition = footnote.match(/[{](IS_TESTNET \? .*?)[}]/);
    assert.ok(condition, "vault closing minimum is conditional on the network");
    const render = new Function("IS_TESTNET", "return (" + condition[1] + ");");
    const rendered = footnote.replace(condition[0], render(isTestnet));
    assert.ok(rendered.includes("0.2 KAS min fee output" + vault + " · L1 network fees at cost"));
    assert.equal((rendered.match(/vault/gi) ?? []).length, isTestnet ? 1 : 0);
  });
}
