import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  AGENT_FRAMEWORK_EXAMPLE_URL,
  AI_CATALOG_PATH,
  MCP_SERVER_CARD_PATH,
  MCP_SERVER_VERSION,
  aiCatalog,
  aiCatalogResponse,
  aiDiscoveryOptionsResponse,
  mcpServerCard,
  mcpServerCardResponse,
} from "./ai-discovery.ts";
import { getDocMarkdownForSlug, llmsFullTxt } from "./docs-markdown.ts";
import { llmsTxt } from "./seo.ts";

const root = fileURLToPath(new URL("..", import.meta.url));
const readWeb = (p) => readFileSync(join(root, p), "utf8");

const MAIN = { site: "https://kasgate.app", gw: "https://gw.kasgate.app" };
const TN10 = { site: "https://testnet.kasgate.app", gw: "https://gw-testnet.kasgate.app" };
const REPO = "https://github.com/Kasgate/kasgate";
const GLAMA = "https://glama.ai/mcp/servers/Kasgate/kasgate";
const NPM = "https://www.npmjs.com/package/@kasgate/mcp-server";

const PARTNERS = ["changenow", "changelly", "topper", "guardarian", "transak", "moonpay", "simplex", "banxa", "ramp network", "mercuryo"];

function assertHeaders(res) {
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("content-type"), "application/json; charset=utf-8");
  assert.match(res.headers.get("cache-control") ?? "", /public/);
  assert.match(res.headers.get("cache-control") ?? "", /max-age=\d+/);
  assert.equal(res.headers.get("access-control-allow-origin"), "*");
}

function assertHygiene(text, label) {
  const lower = text.toLowerCase();
  for (const p of PARTNERS) assert.ok(!lower.includes(p), label + " names partner " + p);
  assert.ok(!/\bbeta\b/i.test(text), label + " contains Beta");
  assert.ok(!/\bv2\b/i.test(text), label + " contains V2");
  assert.ok(!/[\u2014\u2013]/.test(text), label + " contains an em or en dash");
  for (const bad of ["kusdt", "kcc20", "private 402", "payment channel"]) {
    assert.ok(!lower.includes(bad), label + " advertises " + bad);
  }
}

/** Prose strings only: skip URLs, paths, identifiers and schema keys. */
function proseStrings(value, out = []) {
  if (typeof value === "string") {
    if (!/^https?:\/\//.test(value) && !value.startsWith("/") && !value.startsWith("urn:") && !value.startsWith("@") && !/^application\//.test(value) && !/^kaspa/.test(value) && !/^\S+\/\S+$/.test(value)) out.push(value);
  } else if (Array.isArray(value)) {
    for (const v of value) proseStrings(v, out);
  } else if (value && typeof value === "object") {
    for (const v of Object.values(value)) proseStrings(v, out);
  }
  return out;
}

for (const [label, isTestnet, env, other] of [
  ["mainnet", false, MAIN, TN10],
  ["testnet 10", true, TN10, MAIN],
]) {
  test("ai-catalog.json " + label + ": valid JSON, headers, required fields, network aware links", async () => {
    const res = aiCatalogResponse(isTestnet);
    assertHeaders(res);
    const doc = JSON.parse(await res.text());
    assert.equal(doc.specVersion, "0.9");
    assert.equal(doc.host.displayName, "KasGate");
    assert.ok(Array.isArray(doc.entries) && doc.entries.length >= 1);
    const entry = doc.entries.find((e) => e.type === "application/mcp-server-card+json");
    assert.ok(entry, "MCP server card entry");
    assert.match(entry.identifier, /^urn:air:/);
    assert.equal(entry.url, env.site + MCP_SERVER_CARD_PATH);
    const ext = doc.extensions["app.kasgate/discovery"];
    assert.equal(ext.mcpServer.name, "app.kasgate/mcp-server");
    assert.equal(ext.mcpServer.package, "@kasgate/mcp-server");
    assert.equal(ext.mcpServer.transport, "stdio");
    assert.equal(ext.links.repository, REPO);
    assert.equal(ext.links.glama, GLAMA);
    assert.equal(ext.links.npm, NPM);
    assert.equal(ext.links.website, env.site);
    assert.equal(ext.links.gateway, env.gw);
    assert.equal(ext.links.mcpDocs, env.site + "/docs/mcp");
    assert.equal(ext.links.llmsTxt, env.site + "/llms.txt");
    assert.equal(ext.links.llmsFullTxt, env.site + "/llms-full.txt");
    assert.equal(ext.links.aiCatalog, env.site + AI_CATALOG_PATH);
    assert.equal(ext.networks.mainnet.website, MAIN.site);
    assert.equal(ext.networks.mainnet.gateway, MAIN.gw);
    assert.equal(ext.networks.testnet10.website, TN10.site);
    assert.equal(ext.networks.testnet10.gateway, TN10.gw);
    assert.equal(ext.activeNetwork, isTestnet ? "kaspa:testnet-10" : "kaspa:mainnet");
    if (!isTestnet) {
      // Active network links on Mainnet never point at the Testnet 10 hosts.
      for (const k of ["website", "gateway", "mcpDocs", "llmsTxt", "llmsFullTxt", "aiCatalog", "mcpServerCard"]) {
        assert.ok(!ext.links[k].includes("testnet"), "mainnet link " + k + " points at testnet");
      }
    }
    void other;
  });

  test("mcp/server-card.json " + label + ": valid JSON, headers, stdio transport, tools, non custodial model", async () => {
    const res = mcpServerCardResponse(isTestnet);
    assertHeaders(res);
    const card = JSON.parse(await res.text());
    assert.equal(card.name, "app.kasgate/mcp-server");
    assert.equal(card.$schema, "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json");
    assert.ok(card.description.length <= 100);
    assert.equal(card.websiteUrl, env.site + "/docs/mcp");
    assert.equal(card.repository.url, REPO);
    assert.equal(card.transport.type, "stdio");
    assert.equal(card.transport.command, "npx");
    assert.deepEqual(card.transport.args, ["-y", "@kasgate/mcp-server"]);
    assert.equal(card.transport.invocation, "npx -y @kasgate/mcp-server");
    assert.equal(card.packages[0].identifier, "@kasgate/mcp-server");
    assert.equal(card.packages[0].transport.type, "stdio");
    assert.deepEqual(
      card.tools.map((t) => t.name),
      ["list_directory", "quote_endpoint", "call_paid_endpoint", "wallet_status", "budget_status", "pay_invoice_with_kas"],
    );
    assert.equal(card.authentication.required, false);
    assert.match(card.authentication.description, /Non custodial/);
    assert.match(card.authentication.description, /never leaves/);
    assert.equal(card.links.gateway, env.gw);
    assert.equal(card.links.website, env.site);
    assert.equal(card.links.repository, REPO);
    assert.equal(card.links.glama, GLAMA);
    assert.equal(card.links.npm, NPM);
    assert.equal(card.links.aiCatalog, env.site + AI_CATALOG_PATH);
    assert.equal(card.networks.mainnet.gateway, MAIN.gw);
    assert.equal(card.networks.testnet10.gateway, TN10.gw);
    if (!isTestnet) {
      assert.ok(!JSON.stringify(card.tools).toLowerCase().includes("vault"), "no vault tools on mainnet card");
    }
  });

  test("discovery links " + label + ": llms.txt, llms-full.txt, /docs/mcp.md", () => {
    const llms = llmsTxt(isTestnet);
    const full = llmsFullTxt(isTestnet);
    const mcpMd = getDocMarkdownForSlug("mcp", isTestnet);
    assert.ok(mcpMd);
    for (const [name, text] of [["llms.txt", llms], ["llms-full.txt", full], ["docs/mcp.md", mcpMd]]) {
      assert.ok(text.includes(env.site + AI_CATALOG_PATH), name + " missing ai catalog link");
      assert.ok(text.includes(env.site + MCP_SERVER_CARD_PATH), name + " missing server card link");
      assert.ok(text.includes(AGENT_FRAMEWORK_EXAMPLE_URL), name + " missing agent framework example");
      if (!isTestnet) {
        assert.ok(!text.includes(TN10.site + AI_CATALOG_PATH), name + " mainnet links testnet catalog");
      }
    }
    assert.equal(AGENT_FRAMEWORK_EXAMPLE_URL, "https://github.com/Kasgate/kasgate#agent-framework-example");
  });

  test("copy hygiene " + label + ": discovery documents", () => {
    for (const [name, doc] of [["ai-catalog", aiCatalog(isTestnet)], ["server-card", mcpServerCard(isTestnet)]]) {
      const text = JSON.stringify(doc);
      assertHygiene(text, name);
      for (const s of proseStrings(doc)) {
        // "-y" is a CLI flag; everything else in prose must not use hyphens as word joiners.
        const cleaned = s.replace(/(^|\s)-y(\s|$)/g, " ").replace(/@?kasgate\/mcp-server/g, "").replace(/app\.kasgate\/discovery/g, "");
        assert.ok(!/[A-Za-z]-[A-Za-z]/.test(cleaned), name + " prose hyphen: " + s);
      }
    }
  });
}

test("copy hygiene: new link lines in llms.txt and docs/mcp.md", () => {
  for (const isTestnet of [false, true]) {
    const lines = [
      ...llmsTxt(isTestnet).split("\n"),
      ...getDocMarkdownForSlug("mcp", isTestnet).split("\n"),
    ].filter((l) => l.includes("ai-catalog.json") || l.includes("server-card.json") || l.includes("agent-framework-example") || l.includes("Agent Discovery"));
    assert.ok(lines.length >= 3);
    for (const line of lines) {
      assert.ok(!/[\u2014\u2013]/.test(line), "dash in " + line);
      assert.ok(!/\bbeta\b|\bv2\b/i.test(line), "beta or v2 in " + line);
      const prose = line.replace(/https?:\/\/\S+/g, "").replace(/@?kasgate\/mcp-server/g, "").replace(/app\.kasgate\/discovery/g, "");
      assert.ok(!/[A-Za-z]-[A-Za-z]/.test(prose), "prose hyphen in " + line);
    }
  }
});

test("routes: both well known routes are static and delegate to the builders, with CORS preflight", () => {
  const catalog = readWeb("app/.well-known/ai-catalog.json/route.ts");
  const card = readWeb("app/.well-known/mcp/server-card.json/route.ts");
  assert.match(catalog, /aiCatalogResponse\(\)/);
  assert.match(card, /mcpServerCardResponse\(\)/);
  for (const src of [catalog, card]) {
    assert.match(src, /dynamic = "force-static"/);
    assert.match(src, /export function OPTIONS/);
  }
  const pre = aiDiscoveryOptionsResponse();
  assert.equal(pre.status, 204);
  assert.equal(pre.headers.get("access-control-allow-origin"), "*");
});

test("docs/mcp page links both well known files and the agent framework example", () => {
  const page = readWeb("app/docs/mcp/page.tsx");
  assert.match(page, /AI_CATALOG_PATH/);
  assert.match(page, /MCP_SERVER_CARD_PATH/);
  assert.match(page, /AGENT_FRAMEWORK_EXAMPLE_URL/);
  assert.match(page, /siteUrl\(\) \+ AI_CATALOG_PATH/);
  assert.ok(!/[\u2014\u2013]/.test(page), "dash in docs/mcp page");
});

test("tools listed on the server card are real MCP server tools", () => {
  const src = readFileSync(join(root, "..", "..", "packages", "mcp-server-node", "src", "mcp.ts"), "utf8");
  for (const tool of mcpServerCard(false).tools) {
    assert.ok(src.includes('name: "' + tool.name + '"'), "unknown tool " + tool.name);
  }
});

test("MCP server version matches the published @kasgate/mcp-server package", () => {
  const pkg = JSON.parse(readFileSync(join(root, "..", "..", "packages", "mcp-server-node", "package.json"), "utf8"));
  assert.equal(MCP_SERVER_VERSION, "0.1.7");
  assert.equal(MCP_SERVER_VERSION, pkg.version);
  for (const isTestnet of [false, true]) {
    const ext = aiCatalog(isTestnet).extensions["app.kasgate/discovery"];
    assert.equal(ext.mcpServer.version, pkg.version);
    assert.equal(mcpServerCard(isTestnet).version, pkg.version);
  }
});
