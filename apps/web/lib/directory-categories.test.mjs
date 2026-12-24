import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import {
  DIRECTORY_CATEGORIES,
  DIRECTORY_CATEGORY_ENDPOINTS,
  categoryLabel,
  categoryMatches,
  listDirectoryCategories,
  normalizeCategorySlug,
} from "./directory-categories.ts";
import { llmsTxt } from "./seo.ts";

const here = (p) => fileURLToPath(new URL(p, import.meta.url));
const src = (p) => readFileSync(here(p), "utf8");

test("the five canonical categories map to their exact labels", () => {
  assert.deepEqual(
    DIRECTORY_CATEGORIES.map((c) => [c.slug, c.label]),
    [
      ["kaspa", "Kaspa"],
      ["market-data", "Market Data"],
      ["web-tools", "Web Tools"],
      ["network-security", "Network & Security"],
      ["utilities", "Utilities"],
    ],
  );
  for (const c of DIRECTORY_CATEGORIES) {
    assert.equal(normalizeCategorySlug(c.slug), c.slug);
    assert.equal(categoryLabel(c.slug), c.label);
  }
  assert.deepEqual(DIRECTORY_CATEGORY_ENDPOINTS["web-tools"], ["url-to-markdown", "url-screenshot", "pdf-to-markdown", "rss-to-json", "web-metadata"]);
  assert.deepEqual(DIRECTORY_CATEGORY_ENDPOINTS["network-security"], ["dns-whois", "domain-security"]);
});

test("older spellings normalize to the canonical slug and label", () => {
  const cases = [
    ["market data", "market-data", "Market Data"],
    ["Market Data", "market-data", "Market Data"],
    ["MARKET_DATA", "market-data", "Market Data"],
    ["  web_tools  ", "web-tools", "Web Tools"],
    ["Web-Tools", "web-tools", "Web Tools"],
    ["network & security", "network-security", "Network & Security"],
    ["Network & Security", "network-security", "Network & Security"],
    ["network and security", "network-security", "Network & Security"],
    ["  Kaspa ", "kaspa", "Kaspa"],
    ["UTILITIES", "utilities", "Utilities"],
  ];
  for (const [raw, slug, label] of cases) {
    assert.equal(normalizeCategorySlug(raw), slug, raw);
    assert.equal(categoryLabel(raw), label, raw);
  }
});

test("filter lists never duplicate a category across spellings", () => {
  const list = listDirectoryCategories(["utilities", "demo", "market data", "web-tools", "Market Data", "kaspa", "network & security", "market-data", "kaspa node", null, "", "  "]);
  assert.deepEqual(
    list.map((c) => c.label),
    ["Kaspa", "Market Data", "Web Tools", "Network & Security", "Utilities", "Demo", "Kaspa Node"],
  );
  assert.equal(new Set(list.map((c) => c.slug)).size, list.length);
  assert.deepEqual(listDirectoryCategories([]), []);
  assert.deepEqual(listDirectoryCategories([undefined, null, 5]), []);
});

test("filtering by a canonical slug matches legacy spellings", () => {
  assert.equal(categoryMatches("market data", "market-data"), true);
  assert.equal(categoryMatches("Market Data", "market-data"), true);
  assert.equal(categoryMatches("market-data", "market-data"), true);
  assert.equal(categoryMatches("web tools", "market-data"), false);
  assert.equal(categoryMatches(null, "market-data"), false);
  assert.equal(categoryMatches(null, "all"), true);
  assert.equal(categoryMatches("demo", "all"), true);
});

test("unknown, empty and missing categories get graceful labels", () => {
  assert.equal(categoryLabel("demo"), "Demo");
  assert.equal(categoryLabel("kaspa node"), "Kaspa Node");
  assert.equal(categoryLabel("kaspa-node"), "Kaspa Node");
  assert.equal(categoryLabel("dev-tools"), "Dev Tools");
  assert.equal(normalizeCategorySlug("kaspa node"), "kaspa-node");
  for (const v of [null, undefined, "", "   ", 42, {}, "--"]) {
    assert.equal(normalizeCategorySlug(v), null, String(v));
    assert.equal(categoryLabel(v), "", String(v));
  }
});

test("the directory explorer uses the normalized categories for pills, options and badges", () => {
  const explorer = src("../components/directory-explorer.tsx");
  assert.ok(explorer.includes("listDirectoryCategories("));
  assert.ok(explorer.includes("categoryMatches(e.category, category)"));
  assert.ok(explorer.includes("data-directory-category-pill"));
  assert.ok(explorer.includes("{categoryLabel(e.category)}"));
  assert.ok(!explorer.includes("e.category !== category"));
});

const CURLS = [
  "/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800",
  "/p/pdf-to-markdown?url=https://example.com/sample.pdf&max_pages=25",
  "/p/domain-security?domain=kasgate.app",
  "/p/rss-to-json?url=https://example.com/feed.xml&limit=20",
  "/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50",
];
const LABELS = ["Kaspa", "Market Data", "Web Tools", "Network & Security", "Utilities"];

test("docs, llms.txt and README list the five categories and the five utility endpoints", () => {
  const docsPage = src("../app/docs/directory/page.tsx");
  const docsIndex = src("../app/docs/page.tsx");
  const readme = src("../../../README.md");
  const mainnet = llmsTxt(false);
  const testnet = llmsTxt(true);
  assert.ok(docsIndex.includes('href: "/docs/directory"'));
  for (const text of [mainnet, testnet, readme]) {
    for (const label of LABELS) assert.ok(text.includes(label), "missing label " + label);
    for (const curl of CURLS) assert.ok(text.includes(curl), "missing " + curl);
    for (const q of ["full_page=true", "dkim_selector", "max_pages=25", "limit=20", "max_sitemap_urls=50"]) assert.ok(text.includes(q), "missing " + q);
  }
  for (const curl of CURLS) assert.ok(docsPage.includes('"' + curl + '"'), "docs missing " + curl);
  for (const q of ["full_page=true", "dkim_selector"]) assert.ok(docsPage.includes(q), "docs missing " + q);
  assert.ok(docsPage.includes("DIRECTORY_CATEGORIES.map"));
  assert.ok(mainnet.includes("https://gw.kasgate.app/p/url-screenshot"));
  assert.ok(testnet.includes("https://gw-testnet.kasgate.app/p/url-screenshot"));
  assert.ok(mainnet.includes("/docs/directory"));
  assert.ok(testnet.includes("/docs/directory"));
});

test("new directory copy has no dashes, v2, partner names or internal references", () => {
  const files = {
    categories: src("./directory-categories.ts"),
    explorer: src("../components/directory-explorer.tsx"),
    docsPage: src("../app/docs/directory/page.tsx"),
  };
  for (const [name, text] of Object.entries(files)) {
    assert.ok(!/[\u2014\u2013]/.test(text), name + " has an em or en dash");
    assert.ok(!/\bv2\b/i.test(text), name + " mentions v2");
    assert.ok(!/\/workspace\/|\bKA-\d|\bSUE-\d/.test(text), name + " has an internal reference");
  }
  const added = readFileSync(here("../../../README.md"), "utf8").split("### Directory categories and utility pack")[1].split("\n## ")[0];
  for (const text of [added, llmsTxt(false).split("## Directory categories and utility pack")[1].split("\n## ")[0], llmsTxt(true).split("## Directory categories and utility pack")[1].split("\n## ")[0]]) {
    assert.ok(!/[\u2014\u2013]/.test(text));
    const prose = text.replace(/`[^`]*`/g, "").replace(/https?:\/\/\S+/g, "");
    assert.ok(!/[A-Za-z]-[A-Za-z]/.test(prose), "prose hyphen in: " + (prose.match(/\S*[A-Za-z]-[A-Za-z]\S*/) ?? [""])[0]);
    assert.ok(!/\bv2\b/i.test(text));
  }
});
