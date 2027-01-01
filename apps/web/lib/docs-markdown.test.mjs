import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { DOCS_GROUPS, DOCS_GUIDES } from "./docs-catalog.ts";
import { DOC_SLUGS, docsMarkdownResponse, getDocMarkdown, getDocMarkdownForSlug, llmsFullTxt, normalizeDocPath, prefersMarkdown } from "./docs-markdown.ts";
import { resolveDirectoryExampleUrl } from "./directory-example.ts";
import { llmsTxt } from "./seo.ts";
import { DESKTOP_NAV_BEFORE, DEVELOPERS_NAV, PRIMARY_NAV } from "./site-nav.ts";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const readWeb = (rel) => readFileSync(resolve(WEB_ROOT, rel), "utf8");

test("normalizeDocPath handles /docs, /docs.md, all 18 guides and rejects unknown slugs", () => {
  assert.equal(normalizeDocPath("/docs"), "/docs");
  assert.equal(normalizeDocPath("/docs/"), "/docs");
  assert.equal(normalizeDocPath("/docs.md"), "/docs");
  assert.equal(DOC_SLUGS.length, 18);
  for (const slug of DOC_SLUGS) {
    assert.equal(normalizeDocPath("/docs/" + slug), "/docs/" + slug);
    assert.equal(normalizeDocPath("/docs/" + slug + ".md"), "/docs/" + slug);
  }
  assert.equal(normalizeDocPath("/docs/does-not-exist"), null);
  assert.equal(normalizeDocPath("/docs/pay/nested"), null);
  assert.equal(normalizeDocPath("/other"), null);
});

test("prefersMarkdown honors Accept: text/markdown without hijacking browser HTML requests", () => {
  assert.equal(prefersMarkdown("text/markdown"), true);
  assert.equal(prefersMarkdown("text/markdown, */*;q=0.1"), true);
  assert.equal(prefersMarkdown("text/markdown;q=1.0, text/html;q=0.8"), true);
  assert.equal(prefersMarkdown("text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"), false);
  assert.equal(prefersMarkdown("text/html;q=1.0, text/markdown;q=0.5"), false);
  assert.equal(prefersMarkdown("*/*"), false);
  assert.equal(prefersMarkdown(null), false);
});

test("getDocMarkdown generates clean, network-aware Markdown for /docs and all 18 guides", () => {
  for (const isTestnet of [false, true]) {
    const indexMd = getDocMarkdown("/docs", isTestnet);
    assert.ok(indexMd && indexMd.includes("# KasGate Documentation"));
    assert.ok(!indexMd.includes("dagvault.io"));
    assert.ok(!/[\u2014\u2013]/.test(indexMd), "no em or en dashes in docs index md");
    for (const slug of DOC_SLUGS) {
      const md = getDocMarkdown("/docs/" + slug + ".md", isTestnet);
      assert.ok(md && md.startsWith("# "), "missing markdown for " + slug);
      assert.ok(!md.includes("dagvault.io"), "dagvault.io leaked in " + slug);
      assert.ok(!/[\u2014\u2013]/.test(md), "em/en dash in " + slug);
      assert.ok(!/\bv2\b/i.test(md), "v2 label in " + slug);
    }
    const dirMd = getDocMarkdown("/docs/directory", isTestnet);
    assert.ok(dirMd.includes(isTestnet ? "https://testnet.kasgate.app/sample.pdf" : "https://kasgate.app/sample.pdf"));
    assert.ok(dirMd.includes(isTestnet ? "https://testnet.kasgate.app/feed.xml" : "https://kasgate.app/feed.xml"));
  }
});

test("llms.txt includes Where to look task table and llms-full.txt bundles all guides", () => {
  for (const isTestnet of [false, true]) {
    const short = llmsTxt(isTestnet);
    assert.ok(short.includes("## Where to look"));
    assert.ok(short.includes(isTestnet ? "https://gw-testnet.kasgate.app/llms.txt" : "https://gw.kasgate.app/llms.txt"));
    assert.ok(short.includes("/llms-full.txt"));
    assert.ok(short.includes("/docs.md"));
    const full = llmsFullTxt(isTestnet);
    assert.ok(full.length > short.length * 2, "llms-full.txt bundles guides beyond llms.txt");
    assert.ok(full.includes("# KasGate Pay"));
    assert.ok(full.includes("# Agent Budgets and One Line MCP Onboarding"));
    assert.ok(!full.includes("dagvault.io"));
  }
});

test("docs hub groups avoid AI wording and cover all 3 audiences", () => {
  assert.deepEqual(DOCS_GROUPS.map((g) => g.title), ["Merchants", "Developers & API Sellers", "Autonomous Agents"]);
  for (const g of DOCS_GROUPS) {
    assert.ok(!/\bAI\b/.test(g.title + " " + g.description));
  }
  for (const guide of DOCS_GUIDES) {
    assert.ok(!/\bAI\b/.test(guide.title + " " + guide.summary), "AI word in " + guide.slug);
    assert.ok(!/[\u2014\u2013]/.test(guide.title + " " + guide.summary), "dash in " + guide.slug);
  }
});

test("resolveDirectoryExampleUrl prefers item.example_url and falls back cleanly per network", () => {
  assert.equal(
    resolveDirectoryExampleUrl({ slug: "custom", proxy_url: "https://gw.kasgate.app/p/custom", example_url: "https://gw.kasgate.app/p/custom?q=1" }, false),
    "https://gw.kasgate.app/p/custom?q=1",
  );
  assert.equal(
    resolveDirectoryExampleUrl({ slug: "pdf-to-markdown", proxy_url: "https://gw.kasgate.app/p/pdf-to-markdown", example_url: null }, false),
    "https://gw.kasgate.app/p/pdf-to-markdown?url=https://kasgate.app/sample.pdf&max_pages=25",
  );
  assert.equal(
    resolveDirectoryExampleUrl({ slug: "pdf-to-markdown", proxy_url: "https://gw-testnet.kasgate.app/p/pdf-to-markdown", example_url: null }, true),
    "https://gw-testnet.kasgate.app/p/pdf-to-markdown?url=https://testnet.kasgate.app/sample.pdf&max_pages=25",
  );
});

test("Testnet directory examples point away from the stale transaction to a placeholder", () => {
  const stale = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8";
  const base = "https://gw-testnet.kasgate.app/p/";
  for (const [slug, param] of [["kaspa-tx", "txid"], ["kaspa-tx-decode", "tx_id"], ["kcc20-decode", "tx_id"]]) {
    assert.equal(
      resolveDirectoryExampleUrl({ slug, proxy_url: base + slug, example_url: base + slug + "?" + param + "=" + stale }, true),
      base + slug + "?" + param + "=<64_hex_tx_id>",
    );
  }
  assert.equal(
    resolveDirectoryExampleUrl({ slug: "kaspa-tx-decode", proxy_url: base + "kaspa-tx-decode", example_url: null }, true),
    base + "kaspa-tx-decode?tx_id=<64_hex_tx_id>",
  );
  assert.equal(
    resolveDirectoryExampleUrl({ slug: "kaspa-tx-decode", proxy_url: "https://gw.kasgate.app/p/kaspa-tx-decode", example_url: null }, false),
    "https://gw.kasgate.app/p/kaspa-tx-decode?tx_id=1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8",
  );
  const page = readWeb("app/docs/kaspa-l1/page.tsx");
  assert.ok(page.includes("<64_hex_tx_id>") && page.includes("free trial for"));
  assert.ok(!page.includes(stale));
});

test("navigation surfaces Directory, slim mobile menu drops FOOTER_GROUPS, onboarding separates store vs API", () => {
  assert.ok(DEVELOPERS_NAV.some((l) => l.href === "/directory" && l.label === "API Directory"));
  assert.ok(DESKTOP_NAV_BEFORE.some((l) => l.href === "/business" && l.label === "For businesses"));
  assert.ok(DEVELOPERS_NAV.some((l) => l.href === "/developers"));
  assert.ok(PRIMARY_NAV.some((l) => l.href === "/directory"));
  const mobileNav = readWeb("components/mobile-nav.tsx");
  assert.ok(!mobileNav.includes("FOOTER_GROUPS"), "mobile menu must not duplicate footer groups");
  assert.ok(mobileNav.includes("data-network-switch="));
  assert.ok(mobileNav.includes("min-h-[44px]"));
  const onboarding = readWeb("components/onboarding-wizard.tsx");
  assert.ok(onboarding.includes("I&apos;m a store"));
  assert.ok(onboarding.includes("I&apos;m selling an API"));
  assert.ok(onboarding.includes('href="/sell"'));
  assert.ok(!onboarding.includes('{ n: 2, title: "Your API" }'));
  const explorer = readWeb("components/directory-explorer.tsx");
  assert.ok(!explorer.includes("All categories"), "redundant category select removed");
  assert.ok(explorer.includes("data-directory-example-url"));
});

test("getDocMarkdownForSlug resolves index and valid slugs, rejects unknown and traversal segments", async () => {
  for (const isTestnet of [false, true]) {
    const index = getDocMarkdownForSlug("index", isTestnet);
    assert.ok(index && index.startsWith("# KasGate Documentation"), "index maps to /docs");
    for (const slug of DOC_SLUGS) {
      const md = getDocMarkdownForSlug(slug, isTestnet);
      assert.ok(md && md.startsWith("# "), "missing markdown for " + slug);
      assert.equal(md, getDocMarkdown("/docs/" + slug, isTestnet));
    }
    const pay = getDocMarkdownForSlug("pay", isTestnet);
    assert.ok(pay && !pay.startsWith("# KasGate Documentation"), "pay is its own guide");
    const mcp = getDocMarkdownForSlug("mcp", isTestnet);
    assert.ok(mcp && !mcp.startsWith("# KasGate Documentation"), "mcp is its own guide");
    assert.notEqual(pay, mcp);
    assert.equal(getDocMarkdownForSlug("nonexistent", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("../../etc/passwd", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("..%2F..%2Fetc%2Fpasswd", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("%2e%2e", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("pay/nested", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("Pay", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("", isTestnet), null);
    assert.equal(getDocMarkdownForSlug("%E0%A4%A", isTestnet), null);
  }

  const ok = docsMarkdownResponse(getDocMarkdownForSlug("pay"));
  assert.equal(ok.status, 200);
  assert.equal(ok.headers.get("content-type"), "text/markdown; charset=utf-8");
  assert.equal(ok.headers.get("vary"), "Accept");
  const missing = docsMarkdownResponse(getDocMarkdownForSlug("nonexistent"));
  assert.equal(missing.status, 404);
  assert.equal(missing.headers.get("content-type"), "text/plain; charset=utf-8");
  assert.equal(missing.headers.get("vary"), "Accept");
});

test("middleware rewrites Markdown docs by path segment and never passes a query string", () => {
  const mw = readWeb("middleware.ts");
  assert.ok(!mw.includes("searchParams") && !mw.includes('"?path="'), "no query string rewrites");
  assert.ok(mw.includes('url.search = ""'));
  assert.ok(mw.includes('"/api/docs-markdown/" + slug'));
  assert.ok(mw.includes("status: 404"));
  const dyn = readWeb("app/api/docs-markdown/[slug]/route.ts");
  assert.ok(dyn.includes("getDocMarkdownForSlug"));
  const legacy = readWeb("app/api/docs-markdown/route.ts");
  assert.ok(!legacy.includes('?? "/docs"'), "legacy route must not fall back to /docs");
});

test("agent docs markdown parity: gateway budget curls, Testnet MCP network flags, kaspa l1 tx_id and rawTx", () => {
  const prepaid = "A scoped agent key draws from the merchant owner's prepaid balance with that endpoint's seller.";
  for (const isTestnet of [false, true]) {
    const gw = isTestnet ? "https://gw-testnet.kasgate.app" : "https://gw.kasgate.app";
    const other = isTestnet ? "https://gw.kasgate.app/api/agent-budgets" : "https://gw-testnet.kasgate.app/api/agent-budgets";
    const budgets = getDocMarkdown("/docs/agent-budgets.md", isTestnet);
    assert.ok(budgets.includes(gw + "/api/agent-budgets/keys"));
    assert.ok(budgets.includes("curl -sS -X POST " + gw + "/api/agent-budgets/keys"));
    assert.ok(budgets.includes("curl -sS " + gw + "/api/agent-budgets/keys"));
    assert.ok(budgets.includes(gw + "/api/agent-budgets/keys/{key_id}/revoke"));
    assert.ok(budgets.includes("Authorization: Bearer kg_your_merchant_api_key"));
    assert.ok(!budgets.includes(other));
    assert.ok(!budgets.includes("https://kasgate.app/api/agent-budgets"));
    assert.ok(budgets.includes(prepaid), "prepaid balance explanation");

    const mcp = getDocMarkdown("/docs/mcp.md", isTestnet);
    assert.ok(mcp.includes("call_paid_endpoint"));
    assert.ok(mcp.includes("`query` on `call_paid_endpoint`"));
    assert.ok(mcp.includes("~/.kasgate/") && mcp.includes("`0600`"));
    for (const v of ["KASGATE_AGENT_BUDGET_KEY", "KASGATE_MAX_PER_CALL_KAS", "KASGATE_DAILY_LIMIT_KAS", "KASGATE_NETWORK", "KASGATE_GATEWAY_URL"]) {
      assert.ok(mcp.includes(v), "mcp md documents " + v);
    }
    if (isTestnet) {
      assert.ok(mcp.includes("--network testnet-10"));
      assert.ok(mcp.includes("KASGATE_NETWORK=testnet-10"));
      assert.ok(mcp.includes("claude mcp add kasgate -s user -e KASGATE_NETWORK=testnet-10 -- npx -y @kasgate/mcp-server@latest --network testnet-10"));
    } else {
      assert.ok(mcp.includes("claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest"));
      assert.ok(!mcp.includes("--network testnet-10"), "mainnet mcp md stays on mainnet");
    }

    const l1 = getDocMarkdown("/docs/kaspa-l1.md", isTestnet);
    assert.ok(l1.includes("tx_id="));
    assert.ok(!l1.includes("txid="), "no stray txid= in kaspa l1 md");
    assert.ok(l1.includes("rawTx") && l1.includes("PAYMENT-SIGNATURE"));
    assert.ok(l1.includes("X-KasGate-Signature"));
    for (const ep of ["GET /api/l1-webhooks/subscriptions", "POST /api/l1-webhooks/subscriptions", "PATCH /api/l1-webhooks/subscriptions/{sub_id}", "DELETE /api/l1-webhooks/subscriptions/{sub_id}", "/deliveries?limit=25", "/test"]) {
      assert.ok(l1.includes(ep), "kaspa l1 md documents " + ep);
    }
    assert.ok(l1.includes(gw + "/p/kaspa-tx-decode?tx_id="));
    assert.ok(l1.includes(isTestnet ? "<64_hex_tx_id>" : "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"));
    if (isTestnet) {
      assert.ok(l1.includes("https://gw-testnet.kasgate.app/p/kcc20-decode?tx_id=<64_hex_tx_id>"));
      assert.ok(l1.includes("free trial for `kaspa-tx-decode`"));
      assert.ok(!l1.includes("8fef557f"));
      assert.ok(!mcp.includes("8fef557f"));
    }
    else assert.ok(!l1.includes("/p/kcc20-decode?"), "mainnet does not offer kcc20 decode calls");
    for (const md of [budgets, mcp, l1]) {
      assert.ok(!/[\u2014\u2013]/.test(md));
      assert.ok(!/\bkusdt\b/i.test(md) || isTestnet, "mainnet kUSDT excluded");
    }
  }
  const budgetsPage = readWeb("app/docs/agent-budgets/page.tsx");
  assert.ok(!budgetsPage.includes("https://kasgate.app/api/agent-budgets"));
  assert.ok(budgetsPage.includes("prepaid balance with that endpoint"));
  const onboarding = readWeb("components/onboarding-wizard.tsx");
  assert.ok(onboarding.includes('isApiSeller ? "Email (Account / API Seller)" : "Email (Store)"'));
  const dirExample = readWeb("lib/directory-example.ts");
  assert.ok(!dirExample.includes("?txid="));
});
