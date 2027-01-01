import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import {
  MERCHANT_CATEGORIES,
  MERCHANT_CHANNELS,
  filterMerchants,
  merchantCategoryLabel,
  merchantChannelLabel,
  merchantInitials,
  normalizeModerationQueue,
  normalizePublicMerchants,
  normalizeShowcaseSelf,
  safeHttpsUrl,
  safePayLinkHref,
  shouldShowFoundingMerchants,
  showcaseStatusBadge,
  validateShowcaseForm,
} from "./merchants-showcase.ts";
import { PRIMARY_NAV, DESKTOP_NAV_BEFORE, FOOTER_GROUPS } from "./site-nav.ts";
import { PUBLIC_ROUTES, llmsTxt, sitemapEntries } from "./seo.ts";
import { safeNextPath } from "./seller-listing.ts";

const here = (p) => fileURLToPath(new URL(p, import.meta.url));
const src = (p) => readFileSync(here(p), "utf8");

test("channel types and categories have the exact contract slugs and labels", () => {
  assert.deepEqual(
    MERCHANT_CHANNELS.map((c) => [c.slug, c.label]),
    [
      ["online_store", "Online Store"],
      ["shopify", "Shopify"],
      ["woocommerce", "WooCommerce"],
      ["brick_and_mortar", "Brick & Mortar"],
      ["website", "Website"],
    ],
  );
  assert.deepEqual(
    MERCHANT_CATEGORIES.map((c) => [c.slug, c.label]),
    [
      ["retail", "Retail & Goods"],
      ["food-and-drink", "Food & Drink"],
      ["digital-goods", "Digital Goods"],
      ["services", "Services"],
      ["hospitality", "Hospitality & Travel"],
      ["gaming", "Gaming & Media"],
      ["other", "Other"],
    ],
  );
  assert.equal(merchantChannelLabel("brick_and_mortar"), "Brick & Mortar");
  assert.equal(merchantCategoryLabel("food-and-drink"), "Food & Drink");
  assert.equal(merchantCategoryLabel("custom-thing"), "Custom Thing");
  assert.equal(merchantChannelLabel(null), "");
});

test("safeHttpsUrl only accepts absolute https URLs with a valid hostname", () => {
  assert.equal(safeHttpsUrl("https://example.com"), "https://example.com");
  assert.equal(safeHttpsUrl("  https://shop.example.co.uk/logo.png?x=1  "), "https://shop.example.co.uk/logo.png?x=1");
  assert.equal(safeHttpsUrl("HTTPS://Example.com/"), "HTTPS://Example.com/");
  for (const bad of [
    "http://example.com",
    "javascript:alert(1)",
    "javascript:https://example.com",
    "data:image/png;base64,AAAA",
    "/logo.png",
    "//example.com/logo.png",
    "https://",
    "https://localhost",
    "https://exa mple.com",
    "https://example.com/\u0000",
    "https:example.com",
    "https://user:pw@example.com",
    "https://-bad.example",
    "ftp://example.com",
    "",
    null,
    undefined,
    42,
    { url: "https://example.com" },
  ]) {
    assert.equal(safeHttpsUrl(typeof bad === "string" ? bad.replace("\\u0000", "\u0000") : bad), null, String(bad));
  }
});

test("merchantInitials returns one or two uppercase letters with an M fallback", () => {
  assert.equal(merchantInitials("Kaspa Coffee"), "KC");
  assert.equal(merchantInitials("kaspa coffee house"), "KC");
  assert.equal(merchantInitials("Aurora"), "AU");
  assert.equal(merchantInitials("  7 seas  "), "7S");
  assert.equal(merchantInitials(""), "M");
  assert.equal(merchantInitials("   "), "M");
  assert.equal(merchantInitials("!!!"), "M");
  assert.equal(merchantInitials(null), "M");
  assert.equal(merchantInitials(undefined), "M");
});

test("safePayLinkHref only builds /pay/<slug> for safe slugs", () => {
  assert.equal(safePayLinkHref("my-store"), "/pay/my-store");
  assert.equal(safePayLinkHref("My-Store"), "/pay/my-store");
  assert.equal(safePayLinkHref("a"), "/pay/a");
  for (const bad of ["../admin", "a/b", "a..b", "-lead", "trail-", "a b", "a?b", "a#b", "a%2f", "", null, 5, "javascript:alert(1)"]) {
    assert.equal(safePayLinkHref(bad), null, String(bad));
  }
});

test("showcaseStatusBadge maps all four states", () => {
  assert.equal(showcaseStatusBadge(undefined, undefined).label, "Not listed");
  assert.equal(showcaseStatusBadge("pending", false).label, "Not listed");
  assert.equal(showcaseStatusBadge("approved", false).label, "Not listed");
  assert.equal(showcaseStatusBadge("not_listed", true).label, "Not listed");
  assert.equal(showcaseStatusBadge("draft", true).label, "Not listed");
  assert.equal(showcaseStatusBadge("pending", true).label, "Pending review");
  assert.equal(showcaseStatusBadge("approved", true).label, "Approved and live");
  assert.equal(showcaseStatusBadge("rejected", true).label, "Needs changes");
  assert.equal(showcaseStatusBadge("weird", true).label, "Not listed");
});

test("Founding Merchants section shows for 0, 1 and 2 approved merchants and hides from 3", () => {
  assert.equal(shouldShowFoundingMerchants(0), true);
  assert.equal(shouldShowFoundingMerchants(1), true);
  assert.equal(shouldShowFoundingMerchants(2), true);
  assert.equal(shouldShowFoundingMerchants(3), false);
  assert.equal(shouldShowFoundingMerchants(10), false);
  assert.equal(shouldShowFoundingMerchants(undefined), true);
  const explorer = src("../components/merchants-showcase-explorer.tsx");
  assert.ok(explorer.includes("shouldShowFoundingMerchants(approvedCount)"));
  assert.ok(explorer.includes("Be among the first featured merchants"));
  assert.ok(explorer.includes("Founding Merchants"));
  assert.ok(explorer.includes("List your store"));
  assert.ok(explorer.includes("Explore KasGate Pay"));
  assert.ok(explorer.includes("No merchants match your filters"));
  assert.ok(explorer.includes("Clear filters"));
  assert.ok(explorer.includes('rel="noopener noreferrer nofollow"'));
  assert.ok(explorer.includes('referrerPolicy="no-referrer"'));
});

test("public gateway responses normalize safely with missing fields and unsafe URLs", () => {
  const payload = normalizePublicMerchants({
    merchants: [
      { id: "1", slug: "a", business_name: "Alpha", channel_type: "shopify", category: "retail", website_url: "https://alpha.example", logo_url: "http://alpha.example/l.png", pay_link_slug: "alpha" },
      { business_name: "Sample", website_url: "javascript:alert(1)", pay_link_slug: "../x", city: null },
      { slug: "no-name" },
      null,
    ],
    total: 2,
    categories: [{ slug: "retail", label: "Retail & Goods", count: 1 }],
  });
  assert.equal(payload.merchants.length, 2);
  assert.equal(payload.total, 2);
  assert.equal(payload.merchants[0].logo_url, null);
  assert.equal(payload.merchants[0].pay_link_href, "/pay/alpha");
  assert.equal(payload.merchants[0].website_url, "https://alpha.example");
  assert.equal(payload.merchants[1].website_url, null);
  assert.equal(payload.merchants[1].pay_link_href, null);
  assert.equal(payload.merchants[1].short_description, "");
  assert.equal(payload.categories.length >= 7, true);
  assert.equal(payload.channel_types.length >= 5, true);
  assert.deepEqual(normalizePublicMerchants(null), { merchants: [], total: 0, categories: normalizePublicMerchants({}).categories, channel_types: normalizePublicMerchants({}).channel_types });
  assert.deepEqual(normalizePublicMerchants("garbage").merchants, []);

  const filtered = filterMerchants(payload.merchants, "alp", "all", "all");
  assert.deepEqual(filtered.map((m) => m.business_name), ["Alpha"]);
  assert.equal(filterMerchants(payload.merchants, "", "retail", "shopify").length, 1);
  assert.equal(filterMerchants(payload.merchants, "", "gaming", "all").length, 0);
});

test("merchant self service and moderation responses normalize safely", () => {
  const empty = normalizeShowcaseSelf({ profile: null, eligibility: null });
  assert.equal(empty.profile, null);
  assert.equal(empty.eligibility.eligible, false);
  assert.deepEqual(empty.eligibility.reasons, []);
  const full = normalizeShowcaseSelf({
    profile: { id: "p1", opted_in: true, status: "rejected", business_name: "Gamma", rejection_reason: "Logo unclear" },
    eligibility: { email_verified: true, has_active_pay_link: false, has_connected_store: true, reasons: ["x", null] },
  });
  assert.equal(full.profile.status, "rejected");
  assert.equal(full.profile.rejection_reason, "Logo unclear");
  assert.equal(full.eligibility.eligible, true);
  assert.deepEqual(full.eligibility.reasons, ["x"]);
  assert.equal(normalizeModerationQueue({ profiles: [{ id: "a", business_name: "A", website_url: "http://a.example" }, { business_name: "no id" }] }).length, 1);
  assert.equal(normalizeModerationQueue([{ id: "a" }, { id: "b" }]).length, 2);
  assert.deepEqual(normalizeModerationQueue(null), []);
});

test("showcase form validation enforces https URLs, enums and the 240 character limit", () => {
  const base = { opted_in: true, business_name: "Shop", channel_type: "website", website_url: "https://shop.example", category: "retail", short_description: "A nice little shop", city: "", country: "", logo_url: "", pay_link_slug: "" };
  assert.deepEqual(validateShowcaseForm(base), {});
  assert.ok(validateShowcaseForm({ ...base, website_url: "http://shop.example" }).website_url);
  assert.ok(validateShowcaseForm({ ...base, logo_url: "javascript:alert(1)" }).logo_url);
  assert.ok(validateShowcaseForm({ ...base, short_description: "x".repeat(241) }).short_description);
  assert.ok(validateShowcaseForm({ ...base, business_name: "" }).business_name);
  assert.ok(validateShowcaseForm({ ...base, pay_link_slug: "a/b" }).pay_link_slug);
  // The gateway requires the listing fields even when opting out.
  assert.ok(validateShowcaseForm({ ...base, opted_in: false, business_name: "" }).business_name);
  assert.ok(validateShowcaseForm({ ...base, short_description: "Too short" }).short_description);
});

test("sign in keeps the showcase deep link query string and still rejects open redirects", () => {
  assert.equal(safeNextPath("/dashboard?tab=showcase"), "/dashboard?tab=showcase");
  assert.equal(safeNextPath("//evil.example?tab=showcase"), "/dashboard");
  const dash = src("../app/dashboard/page.tsx");
  assert.ok(dash.includes('encodeURIComponent("/dashboard?" + qs)'));
});

test("nav, sitemap, llms.txt, docs and README include the merchants showcase", () => {
  assert.ok(PRIMARY_NAV.some((l) => l.href === "/merchants" && l.label === "Merchants"));
  assert.ok(DESKTOP_NAV_BEFORE.some((l) => l.href === "/merchants" && l.label === "Stores"));
  assert.ok(FOOTER_GROUPS.some((g) => g.links.some((l) => l.href === "/merchants")));
  assert.ok(PUBLIC_ROUTES.includes("/merchants"));
  assert.ok(sitemapEntries(false).some((e) => e.url === "https://kasgate.app/merchants"));
  for (const tn of [true, false]) {
    const txt = llmsTxt(tn);
    assert.ok(txt.includes("/merchants: Merchants Accepting KasGate"), "llms route " + tn);
    assert.ok(txt.includes("## Merchants Accepting KasGate"), "llms section " + tn);
    assert.ok(txt.includes("/v1/merchants returns approved merchants"), "llms endpoint " + tn);
    assert.ok(!txt.includes("/v1/merchants?category="), "llms endpoint has no empty query " + tn);
  }
  for (const f of ["../app/docs/page.tsx", "../app/docs/pay/page.tsx", "../../../README.md", "../app/merchants/page.tsx"]) {
    const s = src(f);
    assert.ok(s.includes("/merchants"), f + " links /merchants");
    assert.ok(s.includes("Merchants Accepting KasGate"), f + " names the showcase");
  }
  for (const f of ["../app/docs/pay/page.tsx", "../../../README.md"]) assert.ok(src(f).includes("GET /v1/merchants"), f + " documents GET /v1/merchants");
  const page = src("../app/merchants/page.tsx");
  assert.ok(page.includes("Looking for pay per call APIs for automated agents?"));
  assert.ok(page.includes('href="/directory"'));
  assert.ok(page.includes("initial.total > 0 ? ("));
});

test("BFF routes proxy the expected gateway paths", () => {
  assert.ok(src("../app/api/merchants/route.ts").includes('gatewayRequest<unknown>("/v1/merchants"'));
  assert.ok(src("../app/api/merchants/route.ts").includes("export async function POST"));
  assert.ok(src("../app/api/merchant/showcase/route.ts").includes('const UPSTREAM = "/api/merchant/showcase"'));
  assert.ok(src("../app/api/admin/merchants/showcase/route.ts").includes('"/api/admin/merchants/showcase"'));
  assert.ok(src("../app/api/admin/merchants/showcase/[profile_id]/review/route.ts").includes('"/api/admin/merchants/showcase/"'));
});

test("new showcase copy has no em dashes, en dashes, prose hyphens or forbidden strings", () => {
  const files = [
    "../app/merchants/page.tsx",
    "../components/merchants-showcase-explorer.tsx",
    "../components/merchant-showcase-panel.tsx",
    "./merchants-showcase.ts",
  ];
  const forbidden = [/\bAI\b/, /\bV2\b/i, /\bKA-\d/, /\bSUE-\d/, /\/workspace\//, /\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b/, /grok/i, /claude/i, /openai/i];
  const attr = /(?:className|href|id|htmlFor|key|rel|type|role|inputMode|placeholder|autoComplete|aria-[a-z]+|data-[a-z-]+)=(?:"[^"]*"|\{[^}]*\})/g;
  const texts = [];
  for (const f of files) {
    const s = src(f).replace(attr, " ");
    for (const m of s.matchAll(/"([^"\n]*)"|'([^'\n]*)'|`([^`]*)`/g)) texts.push([f, m[1] ?? m[2] ?? m[3] ?? ""]);
    for (const m of s.matchAll(/>([^<>{}]+)</g)) texts.push([f, m[1]]);
    for (const m of s.matchAll(/^\s+([A-Z][^<>{}"=;]*)$/gm)) texts.push([f, m[1]]);
  }
  for (const f of ["../../../README.md", "../app/docs/page.tsx", "../app/docs/pay/page.tsx"]) {
    for (const line of src(f).split("\n").filter((l) => /Merchants Accepting KasGate/.test(l) || (/showcase/i.test(l) && /opt in|listing/i.test(l)))) {
      texts.push([f, line.replace(/`[^`]*`/g, " ").replace(attr, " ").replace(/\]\([^)]*\)/g, "]")]);
    }
  }
  for (const tn of [true, false]) {
    const section = llmsTxt(tn).split("## Merchants Accepting KasGate")[1].split("\n## ")[0];
    texts.push(["llms " + tn, section]);
    const route = llmsTxt(tn).split("\n").find((l) => l.includes("/merchants: Merchants Accepting KasGate"));
    texts.push(["llms route " + tn, route ?? ""]);
  }
  let proseCount = 0;
  for (const [f, raw] of texts) {
    const text = raw.replace(/\b(?:food-and-drink|digital-goods|brick_and_mortar|channel_types?)\b/g, " ").replace(/https?:\/\/\S*/g, " ").replace(/\/dashboard\?tab=showcase/g, " ").replace(/\/v1\/merchants\S*/g, " ").replace(/\/api\/[a-z/-]+/g, " ");
    if (!/\s/.test(text.trim()) || !/[a-z]{3}/i.test(text)) continue;
    if (/[{};=]|=>|\bconst\b|\breturn\b/.test(text)) continue; // code, not copy
    if (/^(?:[a-z0-9\[\]#.\/:_-]+\s*)+$/.test(text.trim()) && /(?:^|\s)(?:border|bg|text|rounded|flex|min|mt|px|py|inline|items|gap)-/.test(text)) continue; // Tailwind class lists
    proseCount++;
    assert.ok(!/[\u2014\u2013]/.test(text), f + " dash in: " + text);
    assert.ok(!/[A-Za-z]-[A-Za-z]/.test(text), f + " prose hyphen in: " + text);
    for (const re of forbidden) {
      const checked = f === "../app/merchants/page.tsx" && text.trim() === "The Payment Layer for Humans and AI" && re === forbidden[0] ? "" : text;
      assert.ok(!re.test(checked), f + " forbidden " + re + " in: " + text);
    }
  }
  assert.ok(proseCount > 40, "checked prose strings: " + proseCount);
});
