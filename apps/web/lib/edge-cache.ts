import type { Header, RouteHas } from "next/dist/lib/load-custom-routes";

export const PUBLIC_EDGE_CACHE = "public, s-maxage=60, stale-while-revalidate=300";
export const PRIVATE_CACHE = "private, no-store, max-age=0";

const DOC_SLUGS = [
  "pay", "woocommerce", "shopify", "gatekeeper", "directory", "kaspa-l1", "any-language",
  "metered-pricing", "kasrelay", "reputation", "channels", "covenants", "private-402",
  "zk-receipts", "mcp", "agent-budgets", "agent-keys", "mpp",
];

// These pages render different links or form state for signed in visitors.
export const SESSION_DEPENDENT_PAGES = ["/", "/pay", "/sell", "/merchants", "/docs/pay", "/docs/shopify"];

export const PUBLIC_PAGES = [
  "/", "/about", "/beta", "/contact", "/directory", "/gatekeeper", "/merchants",
  "/pay", "/quickstart", "/sell",
  "/docs", ...DOC_SLUGS.map((slug) => "/docs/" + slug),
  "/legal", "/legal/acceptable-use", "/legal/fees", "/legal/privacy", "/legal/risk", "/legal/terms",
];

const PRIVATE_PREFIXES = [
  "/dashboard", "/login", "/signup", "/logout", "/auth", "/onboarding",
  "/pos", "/go", "/prepaid",
];

const cache = (value: string) => [{ key: "Cache-Control", value }];
const noAuthorization: RouteHas = { type: "header", key: "authorization" };
// Match the raw header: cookie parsers can disagree when a session cookie is duplicated.
const session: RouteHas = { type: "header", key: "cookie", value: ".*[kK][gG]_[sS][eE][sS][sS][iI][oO][nN].*" };
const routerHeaders: RouteHas[] = [
  "rsc", "next-router-prefetch", "next-router-state-tree", "next-router-segment-prefetch", "next-url",
].map((key) => ({ type: "header", key }));

/** Exact allowlist for shared caching. Unknown paths and private routes are never included. */
export function edgeCacheHeaders(): Header[] {
  const rules: Header[] = [];
  const add = (source: string, value: string, extraMissing: RouteHas[] = []) => {
    rules.push({ source, missing: [noAuthorization, ...extraMissing], headers: cache(value) });
  };

  for (const source of PUBLIC_PAGES) {
    // Client navigation responses are React flight data, distinct from the HTML document.
    const missing: RouteHas[] = [...routerHeaders];
    if (SESSION_DEPENDENT_PAGES.includes(source)) missing.push(session);
    add(source, PUBLIC_EDGE_CACHE, missing);
    for (const routerHeader of routerHeaders) {
      rules.push({ source, has: [routerHeader], headers: cache(PRIVATE_CACHE) });
    }
  }

  add("/robots.txt", PUBLIC_EDGE_CACHE);
  add("/sitemap.xml", PUBLIC_EDGE_CACHE);

  for (const source of [
    "/.well-known/ai-catalog.json",
    "/.well-known/mcp/server-card.json",
    "/llms.txt",
    "/llms-full.txt",
  ]) {
    add(source, "public, max-age=300, s-maxage=300");
  }

  for (const source of ["/docs.md", ...DOC_SLUGS.map((slug) => "/docs/" + slug + ".md")]) {
    add(source, "public, max-age=300, s-maxage=300, stale-while-revalidate=600");
  }

  for (const source of SESSION_DEPENDENT_PAGES) {
    rules.push({ source, has: [session], headers: cache(PRIVATE_CACHE) });
  }
  for (const prefix of PRIVATE_PREFIXES) {
    rules.push({ source: prefix + "/:path*", headers: cache(PRIVATE_CACHE) });
  }
  rules.push({ source: "/pay/:path+", headers: cache(PRIVATE_CACHE) });
  // Later rules take precedence. Restore the public embed script after the private checkout pattern.
  add("/pay/v1/auto.js", "public, max-age=300, s-maxage=300, stale-while-revalidate=3600");

  // Do not let static page defaults make authenticated requests shared.
  const publicSources = [...new Set(rules
    .filter((rule) => rule.headers.some((h) => h.value !== PRIVATE_CACHE))
    .map((rule) => rule.source))];
  for (const source of publicSources) {
    rules.push({ source, has: [noAuthorization], headers: cache(PRIVATE_CACHE) });
  }

  return rules;
}
