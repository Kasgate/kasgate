import type { Metadata, MetadataRoute } from "next";
import { IS_TESTNET } from "./config";

/** Public site origins. Mainnet is kasgate.app; the free TN10 sandbox is testnet.kasgate.app. */
export const MAINNET_SITE_URL = "https://kasgate.app";
export const TESTNET_SITE_URL = "https://testnet.kasgate.app";
export const MAINNET_GATEWAY_URL = "https://gw.kasgate.app";
export const MAINNET_API_URL = "https://api.kasgate.app";
export const TESTNET_GATEWAY_URL = "https://gw-testnet.kasgate.app";

/** Shared social preview image, always served from the mainnet host. */
export const OG_IMAGE_URL = `${MAINNET_SITE_URL}/og.png?v=3`;
const OG_IMAGE = { url: OG_IMAGE_URL, width: 1200, height: 630, alt: "KasGate: non custodial Kaspa payments with KasGate Pay, HTTP 402 pay per call APIs and MCP" };

export function siteUrl(isTestnet: boolean = IS_TESTNET): string {
  return isTestnet ? TESTNET_SITE_URL : MAINNET_SITE_URL;
}

/** Absolute URL for a site path on the given network's host. */
export function absoluteUrl(path: string, isTestnet: boolean = IS_TESTNET): string {
  const base = siteUrl(isTestnet);
  return path === "/" ? base : `${base}${path.startsWith("/") ? path : `/${path}`}`;
}

export interface PageSeo {
  title: string;
  description: string;
  /** Site path, e.g. "/pay". Use "/" for the homepage. */
  path: string;
  /** Use the title verbatim instead of the root "%s · KasGate" template (homepage). */
  absoluteTitle?: boolean;
  /** Optional Open Graph / Twitter title when it should differ from the page title (e.g. "KasGate Docs"). */
  socialTitle?: string;
  /** Extra alternates to keep (e.g. the directory manifest type link). */
  alternates?: Metadata["alternates"];
}

/**
 * One metadata shape for every public page: title, description, canonical, Open Graph and Twitter card,
 * all pointing at the shared og image. Canonicals resolve against the root layout's network-aware metadataBase.
 */
export function pageMetadata(seo: PageSeo, isTestnet: boolean = IS_TESTNET): Metadata {
  const url = absoluteUrl(seo.path, isTestnet);
  return {
    title: seo.absoluteTitle ? { absolute: seo.title } : seo.title,
    description: seo.description,
    alternates: { ...(seo.alternates ?? {}), canonical: seo.path },
    openGraph: {
      type: "website",
      siteName: "KasGate",
      url,
      title: seo.socialTitle ?? seo.title,
      description: seo.description,
      images: [OG_IMAGE],
    },
    twitter: {
      card: "summary_large_image",
      title: seo.socialTitle ?? seo.title,
      description: seo.description,
      images: [OG_IMAGE_URL],
    },
  };
}

/** Root layout metadata that depends on the network: metadataBase, and noindex/nofollow on the testnet sandbox. */
export function rootNetworkMetadata(isTestnet: boolean = IS_TESTNET): Metadata {
  const meta: Metadata = { metadataBase: new URL(siteUrl(isTestnet)) };
  if (isTestnet) meta.robots = { index: false, follow: false };
  return meta;
}

export const HOME_SEO = {
  mainnet: {
    title: "KasGate | Non Custodial Kaspa Payments with KasGate Pay and GateKeeper HTTP 402 APIs",
    description:
      "Non custodial Kaspa payments for merchants, APIs and autonomous agents. KasGate Pay checkout with Direct KAS and USDC or USDT settlement, GateKeeper HTTP 402 pay per call APIs, L1 webhooks and MCP. Live on Kaspa Mainnet.",
  },
  testnet: {
    title: "KasGate | Non Custodial Kaspa Payments with KasGate Pay and GateKeeper HTTP 402 APIs on Testnet 10",
    description:
      "Non custodial Kaspa payments for merchants, APIs and autonomous agents. KasGate Pay checkout with Direct KAS and USDC or USDT settlement, GateKeeper HTTP 402 pay per call APIs, L1 webhooks and MCP. Kaspa Testnet 10 sandbox.",
  },
} as const;

export function homeMetadata(isTestnet: boolean = IS_TESTNET): Metadata {
  const copy = isTestnet ? HOME_SEO.testnet : HOME_SEO.mainnet;
  return pageMetadata({ title: copy.title, description: copy.description, path: "/", absoluteTitle: true }, isTestnet);
}

// ---- Sitemap and robots ------------------------------------------------------------------------------------------

/**
 * Public, indexable pages. Audited against every page.tsx under app/. Excluded: /dashboard, /login, /onboarding
 * (account pages), /beta (testnet-only guide that redirects to /quickstart on mainnet) and all /api/* routes.
 */
export const PUBLIC_ROUTES: readonly string[] = [
  "/",
  "/pay",
  "/gatekeeper",
  "/quickstart",
  "/docs",
  "/docs/pay",
  "/docs/woocommerce",
  "/docs/shopify",
  "/docs/gatekeeper",
  "/docs/mpp",
  "/docs/mcp",
  "/docs/agent-keys",
  "/docs/agent-budgets",
  "/docs/any-language",
  "/docs/channels",
  "/docs/covenants",
  "/docs/kasrelay",
  "/docs/metered-pricing",
  "/docs/private-402",
  "/docs/reputation",
  "/docs/directory",
  "/docs/kaspa-l1",
  "/docs/zk-receipts",
  "/directory",
  "/merchants",
  "/sell",
  "/prepaid/refunds",
  "/about",
  "/contact",
  "/legal",
  "/legal/terms",
  "/legal/privacy",
  "/legal/fees",
  "/legal/risk",
  "/legal/acceptable-use",
];

/** Paths search engines should not crawl on mainnet. */
export const PRIVATE_PATHS: readonly string[] = ["/api/", "/dashboard", "/login", "/onboarding"];

export function sitemapEntries(isTestnet: boolean = IS_TESTNET): MetadataRoute.Sitemap {
  if (isTestnet) return [];
  return PUBLIC_ROUTES.map((path) => ({
    url: absoluteUrl(path, false),
    changeFrequency: path === "/" || path === "/directory" ? "daily" : "weekly",
    priority: path === "/" ? 1 : path === "/pay" || path === "/gatekeeper" ? 0.9 : path.startsWith("/legal") ? 0.3 : 0.7,
  }));
}

export function robotsRules(isTestnet: boolean = IS_TESTNET): MetadataRoute.Robots {
  if (isTestnet) return { rules: { userAgent: "*", disallow: "/" } };
  return {
    rules: { userAgent: "*", allow: "/", disallow: [...PRIVATE_PATHS] },
    sitemap: `${MAINNET_SITE_URL}/sitemap.xml`,
    host: MAINNET_SITE_URL,
  };
}

// ---- /llms.txt ---------------------------------------------------------------------------------------------------

const DOC_PAGES: readonly (readonly [string, string])[] = [
  ["/docs", "Docs index"],
  ["/docs/pay", "KasGate Pay merchant guide (auto.js embed, rails, receipts)"],
  ["/docs/woocommerce", "KasGate Pay for WooCommerce setup guide for store owners"],
  ["/docs/shopify", "KasGate Pay for Shopify setup guide for store owners"],
  ["/docs/gatekeeper", "GateKeeper developer guide (HTTP 402, spend caps, MCP setup)"],
  ["/docs/mpp", "Machine Payments Protocol (method=\"kaspa\") on GateKeeper: WWW-Authenticate: Payment, Authorization: Payment, Payment-Receipt"],
  ["/docs/mcp", "MCP server and KasGate Agent Wallet: one command setup for Claude Desktop, Cursor and ChatGPT, with per payment and 24 hour spend caps"],
  ["/docs/agent-budgets", "Scoped agent budget keys with per call, daily, and total spend caps, plus one line MCP onboarding"],
  ["/docs/agent-keys", "Scoped, revocable agent sub keys in the KasGate MCP server: per call and 24 hour limits, expiry, seller allowlist, instant revocation, provenance, and receipt bound earn hooks"],
  ["/docs/any-language", "Calling paid endpoints from any language over HTTP 402, plus OpenAPI 3.1"],
  ["/docs/channels", "Payment channels"],
  ["/docs/metered-pricing", "Metered pricing"],
  ["/docs/private-402", "Private 402 (encrypted request and response bodies)"],
  ["/docs/reputation", "Seller reputation"],
  ["/docs/directory", "Directory categories and self hosted utility pack: URL screenshots, PDF to Markdown, domain security, RSS to JSON, page metadata"],
  ["/docs/kaspa-l1", "Real time Kaspa L1 UTXO webhooks (HMAC SHA256 signed) and pay per call Kaspa L1 APIs"],
  ["/docs/covenants", "Covenant upgrades"],
  ["/docs/kasrelay", "Selling Kaspa node access (KasRelay): live, paid node calls use the 1.5% KasRelay fee, plus pricing abuse resistance"],
  ["/docs/zk-receipts", "ZK receipts trial (local dry run)"],
];

function mainnetLlms(): string {
  const site = MAINNET_SITE_URL;
  return [
    "# KasGate",
    "",
    "> KasGate is LIVE on kaspa:mainnet. KasGate offers two non-custodial payment products on Kaspa:",
    "> KasGate Pay (merchant checkout) and GateKeeper (HTTP 402 Payment Required pay-per-call APIs).",
    "",
    `- Website: ${site}`,
    `- Gateway: ${MAINNET_GATEWAY_URL}`,
    `- API: ${MAINNET_API_URL}`,
    "- Network: kaspa:mainnet (address prefix kaspa:)",
    "",
    "## Where to look",
    "",
    "| Task | URL |",
    "| --- | --- |",
    `| Live gateway index and endpoints | ${MAINNET_GATEWAY_URL}/llms.txt |`,
    `| Complete documentation bundle | ${site}/llms-full.txt |`,
    `| OpenAPI 3.1 JSON and YAML | ${site}/openapi.json and ${site}/openapi.yaml |`,
    `| Markdown docs index (or send Accept: text/markdown) | ${site}/docs.md |`,
    `| KasGate Pay merchant checkout guide | ${site}/docs/pay.md |`,
    `| MCP server and one line setup | ${site}/docs/mcp.md |`,
    `| Scoped agent budget keys | ${site}/docs/agent-budgets.md |`,
    `| Kaspa L1 webhooks and APIs | ${site}/docs/kaspa-l1.md |`,
    `| Directory and utility endpoints | ${site}/docs/directory.md |`,
    `| AI Catalog for agent discovery | ${site}/.well-known/ai-catalog.json |`,
    `| MCP server card for @kasgate/mcp-server | ${site}/.well-known/mcp/server-card.json |`,
    "| OpenAI Agents SDK and Vercel AI SDK stdio MCP example | https://github.com/Kasgate/kasgate#agent-framework-example |",
    "",
    "## KasGate Pay",
    "",
    "Non-custodial checkout for merchants, added with one line of HTML: the auto.js script",
    `(${site}/pay/v1/auto.js). KasGate never holds merchant or buyer funds; payments settle on-chain to the`,
    "merchant, and every checkout can issue a signed kasgate-receipt-v1.",
    "",
    "Five live settlement rails:",
    "",
    "- Direct KAS: the buyer pays in KAS. Protocol fee 0.75% on orders from 26.67 KAS (no protocol fee under 26.67 KAS).",
    "- USDC on Base: the merchant receives USDC on Base.",
    "- USDT on Base: the merchant receives USDT on Base.",
    "- USDT on BNB: the merchant receives USDT on BNB.",
    "- USDT on Solana: the merchant receives USDT on Solana.",
    "",
    "The stablecoin rails (USDC on Base, USDT on Base, USDT on BNB, USDT on Solana) have a 0% on-chain protocol fee.",
    "Their locked quotes include conversion, network, and swap liquidity partner costs, and the exact KAS sent",
    "and stablecoin received are shown before the buyer confirms.",
    "",
    "How the money moves (non custodial): for Direct KAS, the buyer sends KAS straight to the merchant's own kaspa: address,",
    "with the small KasGate protocol fee on orders from 26.67 KAS. For stablecoin rails, the buyer sends KAS straight to the",
    "instant swap partner's one time kaspa: deposit address for that locked quote, and the instant swap partner delivers the",
    "locked USDC or USDT directly to the merchant's destination wallet on their chosen chain. KasGate never takes a deposit.",
    "",
    "Supported wallets: KasWare, Kastle, KaspaCom, plus universal kaspa: QR and direct copy for Kaspium, Tangem, Ledger, OneKey, and Kaspa NG.",
    "Atomic two output stablecoin checkouts never render a single output QR code and show both outputs plus a transaction ID fallback.",
    "",
    "Direct kUSDT on Kaspa L1 (kusdt:kaspa): experimental on Kaspa Testnet 10 only. The buyer pays kUSDT straight to the merchant kaspatest: address through a KCC-20 covenant, with 6 decimals and no cross chain swap.",
    "The kUSDT checkout shows the merchant address, the exact 6 decimal amount and the pinned Testnet 10 covenant id, with no QR code. kUSDT Wallet can send it directly, and other wallets use the transaction ID confirmation form.",
    "On Kaspa Mainnet, kusdt:kaspa stays gated and cannot be selected or submitted until an independent audit and liquidity.",
    "",
    `Product page: ${site}/pay`,
    `Merchant guide: ${site}/docs/pay`,
    "",
    "Merchant sign up: merchants can open a store with a 6 digit email code and add a passkey later, or sign in with a Kaspa wallet.",
    `Get started: ${site}/onboarding`,
    "",
    "Buyer tax receipts: after a payment settles, the buyer can download a 25 column tax CSV, print or save a 1 page PDF receipt,",
    "and open the permanent receipt page at /pay/receipt/<session_id>. Merchants see the same unified order view in the dashboard",
    `under Orders & Receipts. Receipts are BIP 340 signed and can be verified against ${MAINNET_GATEWAY_URL}/.well-known/kasgate-keys.json.`,
    "",
    "Seller FAQ for stores new to crypto: what KAS is, opening a store without a crypto wallet, when you get paid, and how to cash out.",
    `Seller FAQ: ${site}/docs/pay#seller-faq`,
    "",
    "## GateKeeper: HTTP 402 Payment Required",
    "",
    "Pay-per-call APIs on Kaspa. A request without payment gets HTTP 402 Payment Required with a payment challenge;",
    "the caller pays in KAS and retries with the payment. Protocol fee 1.0%: platform fee = max(ceil(1% of the price), 0.2 KAS), rounded up to a whole sompi. The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1.",
    "Worked example: a 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Kaspa network fees are passed on at cost.",
    `Fee details: ${site}/legal/fees#gatekeeper`,
    "",
    `Product page: ${site}/gatekeeper`,
    `Quickstart: ${site}/quickstart`,

    "## GateKeeper: Machine Payments Protocol (method=\"kaspa\")",
    "",
    "GateKeeper also supports the Machine Payments Protocol from draft-httpauth-payment-01 with method=\"kaspa\".",
    "It is additive: the HTTP 402 response carries WWW-Authenticate: Payment challenges (intent=\"charge\", and",
    "intent=\"session\" when prepaid sessions apply) alongside the existing x402 (PAYMENT-REQUIRED) header. k402 offers are in the HTTP 402 JSON response body.",
    "The client retries with Authorization: Payment <base64url JSON>, using payload type txid, rawTx, or prepaid.",
    "A successful response returns Payment-Receipt <base64url JSON> with a BIP 340 signed receipt and keysUrl",
    `(${MAINNET_GATEWAY_URL}/.well-known/kasgate-keys.json).`,
    "",
    `MPP guide: ${site}/docs/mpp`,
    "Open companion spec: https://github.com/Kasgate/kasgate/blob/main/docs/specs/mpp-method-kaspa-01.md",
    "",
    "## No answer, no charge",
    "",
    "Prepaid sessions and Machine Payments Protocol intent=\"session\": if the upstream API returns HTTP 5xx, times out, or fails",
    "to respond (502 or a connection error), the gateway automatically refunds the full call debit back to the prepaid balance.",
    "The prepaid receipt in the X-KasGate-Prepaid-Receipt header shows status: \"refunded\". If a worker stops mid request before",
    "recording the upstream status, a background sweeper restores the held debit automatically (default 15 minute window).",
    "Nothing touches the chain.",
    "",
    "Direct on chain per call payments (kaspa-exact-v2 and Machine Payments Protocol intent=\"charge\"): Kaspa Layer 1 payments",
    "settle straight to the seller before the upstream API is called, and KasGate never holds custody, so an on chain transaction",
    "cannot be reversed. If the upstream returns HTTP 5xx or fails to respond, the same transaction ID can be resent for up to",
    "3 total attempts within 10 minutes without paying again. This includes k402 payments and Machine Payments Protocol",
    "intent=\"charge\" payments submitted as txid only. If the call still fails after the retries are used up, the seller share is",
    "automatically credited to the prepaid balance with that seller, and the failing response carries X-KasGate-Credit. If the",
    "10 minute retry window closes first, the background sweep applies the credit after the window plus a short grace period.",
    "Credits apply only to x402 (kaspa-exact-v2) payments and signed rawTx Machine Payments Protocol intent=\"charge\" payments",
    "with a proven P2PK Schnorr payer key, when the seller has failed delivery credits enabled (on by default; sellers can opt out,",
    "and can also opt out of timeout credits specifically). k402 payments and txid only charge payments do not get automatic",
    "prepaid credit, because they do not prove a P2PK Schnorr payer key. The small protocol treasury fee is not reversed.",
    "",
    "What counts as an answer: upstream 4xx responses (such as 400 or 404 from the API itself) count as a delivered answer and",
    "are not refunded. Oversized upstream bodies refused by the proxy size limit are not credited on direct Layer 1 payments.",
    "Prepaid calls do refund them.",
    "",
    `Details: ${site}/docs/gatekeeper#no-answer-no-charge and ${site}/docs/mpp#no-answer-no-charge`,
    "",
    "## Pricing abuse resistance",
    "",
    "Price change cooldowns and spike warnings: every item in GET /v1/directory and GET /.well-known/kasrelay.json can carry",
    "price_updated_at, previous_price_sompi, price_spike_warning, circuit_broken, circuit_broken_until, reputation_score (0 to 100,",
    "100 by default) and dispute_count_30d (0 by default). The directory shows a Price spike badge, a Paused badge while a listing is",
    "circuit broken, and the reputation score with the dispute count when either is below the default.",
    "",
    "Buyer and agent price pinning: send X-KasGate-Expected-Price-Sompi, X-KasGate-Max-Drift-Bps and X-KasGate-Max-Price-Sompi.",
    "If the seller quote drifts above the pin, the gateway returns HTTP 409 price_drift_exceeded.",
    "",
    "Receipt backed disputes: POST /v1/disputes accepts { receipt, reason, details } with a signed `kasgate-receipt-v2` that includes",
    "response_sha256 and the payment proof. Disputes are non custodial and feed into reputation demotion and temporary circuit breaking.",
    `Details: ${site}/docs/kasrelay#pricing-abuse-resistance`,
    "",
    "## Directory categories and utility pack",
    "",
    "The public directory groups endpoints into five categories: Kaspa (`kaspa`), Market Data (`market-data`),",
    "Web Tools (`web-tools`), Network & Security (`network-security`) and Utilities (`utilities`). Older spellings such as",
    "`market data` are matched to the same category.",
    "",
    "Self hosted utility endpoints (a request without payment gets HTTP 402 with the payment terms):",
    `- GET ${MAINNET_GATEWAY_URL}/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800 : URL Screenshot and PDF Render (format png or pdf, optional full_page=true)`,
    `- GET ${MAINNET_GATEWAY_URL}/p/pdf-to-markdown?url=${MAINNET_SITE_URL}/sample.pdf&max_pages=25 : PDF to Markdown and Table Extractor`,
    `- GET ${MAINNET_GATEWAY_URL}/p/domain-security?domain=kasgate.app : Domain Security and TLS Audit (certificate expiry, issuer and SANs, HTTP security headers, SPF, DMARC, optional dkim_selector)`,
    `- GET ${MAINNET_GATEWAY_URL}/p/rss-to-json?url=${MAINNET_SITE_URL}/feed.xml&limit=20 : RSS and Atom Feed Normalizer`,
    `- GET ${MAINNET_GATEWAY_URL}/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50 : Structured Metadata and Sitemap Extractor (OpenGraph, Twitter cards, JSON LD, sitemap URLs)`,
    `Details: ${site}/docs/directory`,
    "",
    "## Kaspa L1 webhooks and pay per call APIs",
    "",
    "Real time Kaspa L1 webhooks deliver HMAC SHA256 signed HTTPS events (utxo.incoming, utxo.outgoing, utxo.confirmed) with a five minute replay window.",
    "Manage subscriptions at /dashboard?tab=l1-webhooks or via /api/l1-webhooks/subscriptions (prepaid via X-KasGate-Prepaid or HTTP 402 via PAYMENT-SIGNATURE).",
    "Pay per call Kaspa L1 endpoints (category kaspa, 60000000 sompi, 1 free trial call):",
    `- GET ${MAINNET_GATEWAY_URL}/p/kaspa-utxos?address=kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5&limit=100 : Live Kaspa address UTXOs from a pruned node`,
    `- GET ${MAINNET_GATEWAY_URL}/p/kaspa-tx-decode?tx_id=1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8 : Normalized Kaspa transaction decoder`,
    "Note: /p/kcc20-decode is available on Testnet 10 only and is not live on Mainnet.",
    `Details: ${site}/docs/kaspa-l1`,
    "",
    "## Merchants Accepting KasGate",
    "",
    "Merchants Accepting KasGate is a public, opt in showcase of stores that accept KasGate payments. Listing is free, merchants choose to opt in from the dashboard,",
    "and every submission is reviewed before it appears. The page is separate from the API directory, which lists pay per call APIs.",
    `Showcase: ${site}/merchants`,
    `Public list: GET ${MAINNET_GATEWAY_URL}/v1/merchants returns approved merchants with total, categories and channel_types.`,
    "Channel types: online_store, shopify, woocommerce, brick_and_mortar, website. Categories: retail, food-and-drink, digital-goods, services, hospitality, gaming, other.",
    "",
    "## Agent budgets and one line MCP onboarding",
    "",
    "Scoped agent budget keys (kgb_...) give autonomous agents and MCP clients a capped spending budget, with per call, daily, and total spend caps,",
    "an optional endpoint allowlist, optional expiry, and instant revoke. Manage them at /dashboard?tab=agent-budgets.",
    "Local safety caps: KASGATE_AGENT_BUDGET_KEY, KASGATE_MAX_PER_CALL_KAS, KASGATE_DAILY_LIMIT_KAS.",
    "One line MCP setup: claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest (Claude Code), or npx -y @kasgate/mcp-server (Cursor or any MCP client).",
    "On first run the local wallet is set up automatically in ~/.kasgate/ with strict 0600 permissions, and the private key never leaves your machine.",
    "Buyer guarantees: try free with no wallet, and nothing is charged if the upstream call fails.",
    `Details: ${site}/docs/agent-budgets`,
    "",
    "## Testnet sandbox",
    "",
    `The free TN10 sandbox stays live at ${TESTNET_SITE_URL} (kaspa:testnet-10, gateway ${TESTNET_GATEWAY_URL}).`,
    "",
    "## Public routes",
    "",
    `- ${site}/pay: KasGate Pay`,
    `- ${site}/gatekeeper: GateKeeper`,
    `- ${site}/quickstart: Quickstart for sellers and buyers`,
    ...DOC_PAGES.map(([path, label]) => `- ${site}${path}: ${label}`),
    `- ${site}/directory: API directory with one click Run Free Trial playground (POST ${MAINNET_GATEWAY_URL}/v1/directory/{slug}/playground-trial)`,
    `- ${site}/pay: KasGate Pay landing page with an interactive checkout preview for merchants`,
    `- ${site}/dashboard: Merchant dashboard with a guided three step setup checklist`,
    `- ${site}/merchants: Merchants Accepting KasGate, an opt in showcase of stores that accept KasGate`,
    `- ${site}/sell: no code seller listing wizard, turn a public API into a paid pay per call link`,
    `- ${site}/directory/manifest.json: machine-readable directory manifest`,
    `- ${site}/openapi.json: OpenAPI 3.1 specification`,
    `- GET ${MAINNET_GATEWAY_URL}/v1/public/feed: public read-only feed of settled KasGate Pay payments`,
    `- ${site}/legal: terms, privacy, fees, risk and acceptable use policies`,
    `- ${site}/contact: contact`,
    "",
  ].join("\n");
}

function testnetLlms(): string {
  const site = TESTNET_SITE_URL;
  return [
    "# KasGate (Testnet-10 sandbox)",
    "",
    "> This is the free KasGate sandbox on kaspa:testnet-10. Testnet KAS has no value; do not send mainnet funds here.",
    `> KasGate is live on kaspa:mainnet at ${MAINNET_SITE_URL}.`,
    "",
    `- Website: ${site}`,
    `- Gateway: ${TESTNET_GATEWAY_URL}`,
    "- Network: kaspa:testnet-10 (address prefix kaspatest:)",
    "- Mainnet: " + MAINNET_SITE_URL + " (gateway " + MAINNET_GATEWAY_URL + ", API " + MAINNET_API_URL + ")",
    "",
    "## Where to look",
    "",
    "| Task | URL |",
    "| --- | --- |",
    `| Live Testnet 10 gateway index | ${TESTNET_GATEWAY_URL}/llms.txt |`,
    `| Complete documentation bundle | ${site}/llms-full.txt |`,
    `| OpenAPI 3.1 JSON and YAML | ${site}/openapi.json and ${site}/openapi.yaml |`,
    `| Markdown docs index (or send Accept: text/markdown) | ${site}/docs.md |`,
    `| KasGate Pay merchant checkout guide | ${site}/docs/pay.md |`,
    `| MCP server and one line setup | ${site}/docs/mcp.md |`,
    `| Scoped agent budget keys | ${site}/docs/agent-budgets.md |`,
    `| Kaspa L1 webhooks and APIs | ${site}/docs/kaspa-l1.md |`,
    `| Directory and utility endpoints | ${site}/docs/directory.md |`,
    `| AI Catalog for agent discovery | ${site}/.well-known/ai-catalog.json |`,
    `| MCP server card for @kasgate/mcp-server | ${site}/.well-known/mcp/server-card.json |`,
    "| OpenAI Agents SDK and Vercel AI SDK stdio MCP example | https://github.com/Kasgate/kasgate#agent-framework-example |",
    "",
    "## Products on the sandbox",
    "",
    "- KasGate Pay: one-line auto.js non-custodial checkout demo (Direct KAS and stablecoin settlement demos).",
    "- How the money moves (non custodial): for Direct KAS, the buyer sends KAS straight to the merchant's own kaspatest: address, with the small KasGate protocol fee on orders from 26.67 KAS. For stablecoin rails, the buyer sends KAS straight to the instant swap partner's one time kaspatest: deposit address for that locked quote, and the instant swap partner delivers the locked USDC or USDT directly to the merchant's destination wallet on their chosen chain (simulated on this testnet sandbox). KasGate never takes a deposit or holds merchant or buyer funds.",
    "- Supported wallets: KasWare, Kastle, KaspaCom, plus universal kaspa: QR and direct copy for Kaspium, Tangem, Ledger, OneKey, and Kaspa NG (atomic two output stablecoin checkouts never render a single output QR code).",
    "- Direct kUSDT on Kaspa L1 (kusdt:kaspa): Testnet 10 experimental. Direct KCC-20 covenant settlement with 6 decimals and no cross chain swap, paid with kUSDT Wallet or a transaction ID, with no QR code. Gated on Mainnet until an independent audit and liquidity.",
    "- GateKeeper: HTTP 402 Payment Required pay per call APIs. Protocol fee 1.0%: platform fee = max(ceil(1% of the price), 0.2 KAS), rounded up to a whole sompi. The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1.",
    "  Worked example: a 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Kaspa network fees are passed on at cost.",
    `  Fee details: ${site}/legal/fees#gatekeeper`,
    "- GateKeeper Machine Payments Protocol (method=\"kaspa\"): additive rail on the same HTTP 402 responses, with",
    "  WWW-Authenticate: Payment challenges, Authorization: Payment retries, and Payment-Receipt success receipts.",
    `  MPP guide: ${site}/docs/mpp`,
    "- Merchant sign up: merchants can open a store with a 6 digit email code and add a passkey later, or sign in with a Kaspa wallet.",
    `  Get started: ${site}/onboarding`,
    "- Buyer tax receipts: after a payment settles, the buyer can download a 25 column tax CSV, print or save a 1 page PDF receipt,",
    "  and open the permanent receipt page at /pay/receipt/<session_id>. Merchants see the same unified order view in the dashboard",
    `  under Orders & Receipts. Receipts are BIP 340 signed and can be verified against ${TESTNET_GATEWAY_URL}/.well-known/kasgate-keys.json.`,
    "",
    "- Seller FAQ for stores new to crypto: what KAS is, opening a store without a crypto wallet, when you get paid, and how to cash out.",
    `  Seller FAQ: ${site}/docs/pay#seller-faq`,
    "- No answer, no charge: if a paid call gets no answer from the upstream API, prepaid sessions (including Machine Payments Protocol",
    "  intent=\"session\") get the full call debit refunded to the prepaid balance automatically, and the prepaid receipt in the",
    "  X-KasGate-Prepaid-Receipt header shows status: \"refunded\". A background sweeper restores debits held by a worker that stopped",
    "  mid request (default 15 minute window). Nothing touches the chain.",
    "  Direct on chain per call payments (kaspa-exact-v2 and intent=\"charge\") settle straight to the seller before the upstream API is",
    "  called, so they cannot be reversed. Instead, the same transaction ID can be resent for up to 3 total attempts within 10 minutes",
    "  without paying again. This includes k402 payments and Machine Payments Protocol intent=\"charge\" payments submitted as txid only.",
    "  If the call still fails after the retries are used up, the seller share is automatically credited to the prepaid balance with that",
    "  seller, and the failing response carries X-KasGate-Credit. If the 10 minute retry window closes first, the background sweep applies",
    "  the credit after the window plus a short grace period. Credits apply only to x402 (kaspa-exact-v2) payments and signed rawTx",
    "  Machine Payments Protocol intent=\"charge\" payments with a proven P2PK Schnorr payer key, when the seller has failed delivery",
    "  credits enabled (on by default; sellers can opt out, and can also opt out of timeout credits specifically). k402 payments and",
    "  txid only charge payments do not get automatic prepaid credit, because they do not prove a P2PK Schnorr payer key. The small",
    "  protocol treasury fee is not reversed. Upstream 4xx responses (such as 400 or 404 from the API itself) count as a delivered answer",
    "  and are not refunded. Oversized upstream bodies refused by the proxy size limit are not credited on direct Layer 1 payments.",
    "  Prepaid calls do refund them.",
    `  Details: ${site}/docs/gatekeeper#no-answer-no-charge and ${site}/docs/mpp#no-answer-no-charge`,
    "",
    "## Pricing abuse resistance",
    "",
    "Price change cooldowns and spike warnings: every item in GET /v1/directory and GET /.well-known/kasrelay.json can carry",
    "price_updated_at, previous_price_sompi, price_spike_warning, circuit_broken, circuit_broken_until, reputation_score (0 to 100,",
    "100 by default) and dispute_count_30d (0 by default). The directory shows a Price spike badge, a Paused badge while a listing is",
    "circuit broken, and the reputation score with the dispute count when either is below the default.",
    "",
    "Buyer and agent price pinning: send X-KasGate-Expected-Price-Sompi, X-KasGate-Max-Drift-Bps and X-KasGate-Max-Price-Sompi.",
    "If the seller quote drifts above the pin, the gateway returns HTTP 409 price_drift_exceeded.",
    "",
    "Receipt backed disputes: POST /v1/disputes accepts { receipt, reason, details } with a signed `kasgate-receipt-v2` that includes",
    "response_sha256 and the payment proof. Disputes are non custodial and feed into reputation demotion and temporary circuit breaking.",
    `Details: ${site}/docs/kasrelay#pricing-abuse-resistance`,
    "",
    "## Directory categories and utility pack",
    "",
    "The public directory groups endpoints into five categories: Kaspa (`kaspa`), Market Data (`market-data`),",
    "Web Tools (`web-tools`), Network & Security (`network-security`) and Utilities (`utilities`). Older spellings such as",
    "`market data` are matched to the same category.",
    "",
    "Self hosted utility endpoints (a request without payment gets HTTP 402 with the payment terms):",
    `- GET ${TESTNET_GATEWAY_URL}/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800 : URL Screenshot and PDF Render (format png or pdf, optional full_page=true)`,
    `- GET ${TESTNET_GATEWAY_URL}/p/pdf-to-markdown?url=${TESTNET_SITE_URL}/sample.pdf&max_pages=25 : PDF to Markdown and Table Extractor`,
    `- GET ${TESTNET_GATEWAY_URL}/p/domain-security?domain=kasgate.app : Domain Security and TLS Audit (certificate expiry, issuer and SANs, HTTP security headers, SPF, DMARC, optional dkim_selector)`,
    `- GET ${TESTNET_GATEWAY_URL}/p/rss-to-json?url=${TESTNET_SITE_URL}/feed.xml&limit=20 : RSS and Atom Feed Normalizer`,
    `- GET ${TESTNET_GATEWAY_URL}/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50 : Structured Metadata and Sitemap Extractor (OpenGraph, Twitter cards, JSON LD, sitemap URLs)`,
    `Details: ${site}/docs/directory`,
    "",
    "## Kaspa L1 webhooks and pay per call APIs",
    "",
    "Real time Kaspa L1 webhooks deliver HMAC SHA256 signed HTTPS events (utxo.incoming, utxo.outgoing, utxo.confirmed) with a five minute replay window.",
    "Manage subscriptions at /dashboard?tab=l1-webhooks or via /api/l1-webhooks/subscriptions (prepaid via X-KasGate-Prepaid or HTTP 402 via PAYMENT-SIGNATURE).",
    "Pay per call Kaspa L1 endpoints (category kaspa, 60000000 sompi, 1 free trial call):",
    `- GET ${TESTNET_GATEWAY_URL}/p/kaspa-utxos?address=<kaspatest_address>&limit=100 : Live Kaspa address UTXOs from a pruned node`,
    `- GET ${TESTNET_GATEWAY_URL}/p/kaspa-tx-decode?tx_id=<64_hex_tx_id> : Normalized Kaspa transaction decoder`,
    `- GET ${TESTNET_GATEWAY_URL}/p/kcc20-decode?tx_id=<64_hex_tx_id> : KCC20 transaction decoder (Testnet 10 only)`,
    `Details: ${site}/docs/kaspa-l1`,
    "",
    "## Merchants Accepting KasGate",
    "",
    "Merchants Accepting KasGate is a public, opt in showcase of stores that accept KasGate payments. Listing is free, merchants choose to opt in from the dashboard,",
    "and every submission is reviewed before it appears. The page is separate from the API directory, which lists pay per call APIs.",
    `Showcase: ${site}/merchants`,
    `Public list: GET ${TESTNET_GATEWAY_URL}/v1/merchants returns approved merchants with total, categories and channel_types.`,
    "Channel types: online_store, shopify, woocommerce, brick_and_mortar, website. Categories: retail, food-and-drink, digital-goods, services, hospitality, gaming, other.",
    "",
    "## Agent budgets and one line MCP onboarding",
    "",
    "Scoped agent budget keys (kgb_...) give autonomous agents and MCP clients a capped spending budget, with per call, daily, and total spend caps,",
    "an optional endpoint allowlist, optional expiry, and instant revoke. Manage them at /dashboard?tab=agent-budgets.",
    "Local safety caps: KASGATE_AGENT_BUDGET_KEY, KASGATE_MAX_PER_CALL_KAS, KASGATE_DAILY_LIMIT_KAS.",
    "One line MCP setup: claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest (Claude Code), or npx -y @kasgate/mcp-server (Cursor or any MCP client).",
    "On first run the local wallet is set up automatically in ~/.kasgate/ with strict 0600 permissions, and the private key never leaves your machine.",
    "Buyer guarantees: try free with no wallet, and nothing is charged if the upstream call fails.",
    `Details: ${site}/docs/agent-budgets`,
    "",
    "## Public routes",
    "",
    `- ${site}/pay: KasGate Pay demo`,
    `- ${site}/gatekeeper: GateKeeper`,
    `- ${site}/quickstart: Quickstart for sellers and buyers`,
    `- ${site}/beta: Testnet guide`,
    ...DOC_PAGES.map(([path, label]) => `- ${site}${path}: ${label}`),
    `- ${site}/directory: API directory with one click Run Free Trial playground (POST ${TESTNET_GATEWAY_URL}/v1/directory/{slug}/playground-trial)`,
    `- ${site}/pay: KasGate Pay sandbox with an interactive checkout preview for merchants`,
    `- ${site}/dashboard: Merchant dashboard with a guided three step setup checklist`,
    `- ${site}/merchants: Merchants Accepting KasGate, an opt in showcase of stores that accept KasGate`,
    `- ${site}/sell: no code seller listing wizard, turn a public API into a paid pay per call link`,
    `- ${site}/directory/manifest.json: machine-readable directory manifest`,
    `- ${site}/openapi.json: OpenAPI 3.1 specification`,
    "",
  ].join("\n");
}

export function llmsTxt(isTestnet: boolean = IS_TESTNET): string {
  return isTestnet ? testnetLlms() : mainnetLlms();
}

// ---- JSON-LD -----------------------------------------------------------------------------------------------------

/** Serialize JSON-LD safely for an inline <script>: "<" becomes \u003c so "</script>" can never appear. */
export function serializeJsonLd(data: unknown): string {
  return JSON.stringify(data).replace(/</g, "\\u003c");
}

const ORGANIZATION_ID = `${MAINNET_SITE_URL}/#organization`;

/** Brand entity description shared by the homepage Organization and WebSite structured data. */
export const BRAND_DESCRIPTION =
  "The Payment Layer for Humans and AI. Non custodial Kaspa payments for merchants, HTTP 402 APIs, and autonomous AI agents.";

/** Official KasGate profiles that identify the same brand entity. */
export const BRAND_SAME_AS: readonly string[] = [
  "https://x.com/KasGateHQ",
  "https://github.com/Kasgate/kasgate",
  "https://www.npmjs.com/package/@kasgate/mcp-server",
];

export function organizationJsonLd(isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  const site = siteUrl(isTestnet);
  return {
    "@context": "https://schema.org",
    "@type": "Organization",
    "@id": ORGANIZATION_ID,
    name: "KasGate",
    alternateName: "KasGate Pay",
    url: site,
    logo: `${site}/icon-192.png`,
    description: BRAND_DESCRIPTION,
    sameAs: [...BRAND_SAME_AS],
  };
}

export function webSiteJsonLd(isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  const site = siteUrl(isTestnet);
  return {
    "@context": "https://schema.org",
    "@type": "WebSite",
    "@id": `${site}/#website`,
    name: "KasGate",
    alternateName: "KasGate Pay",
    url: site,
    logo: `${site}/icon-192.png`,
    description: BRAND_DESCRIPTION,
    sameAs: [...BRAND_SAME_AS],
    publisher: { "@id": ORGANIZATION_ID },
  };
}

export function softwareApplicationJsonLd(product: "pay" | "gatekeeper", isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  const network = isTestnet ? "Kaspa testnet-10" : "Kaspa mainnet";
  const common = {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    applicationCategory: "BusinessApplication",
    operatingSystem: "Web",
    publisher: { "@id": ORGANIZATION_ID },
    image: OG_IMAGE_URL,
  };
  if (product === "pay") {
    return {
      ...common,
      name: "KasGate Pay",
      url: absoluteUrl("/pay", isTestnet),
      description: `Non-custodial $KAS merchant checkout on ${network}, added with one line of auto.js, with Direct KAS and USDC/USDT stablecoin settlement.`,
    };
  }
  return {
    ...common,
    name: "KasGate GateKeeper",
    url: absoluteUrl("/gatekeeper", isTestnet),
    description: `HTTP 402 Payment Required pay-per-call APIs on ${network}, settled in KAS.`,
  };
}

// ---- /about ------------------------------------------------------------------------------------------------------

/** Founder portrait served from apps/web/public. */
export const FOUNDER_PORTRAIT_PATH = "/kyle-fry-founder.jpg";
const FOUNDER_ID = `${MAINNET_SITE_URL}/about#kyle-fry`;

export const ABOUT_SEO = {
  title: "About KasGate",
  description:
    "KasGate is non custodial payment infrastructure built on Kaspa so online stores, local merchants, APIs, and autonomous AI agents can accept instant payments without giving up custody of their funds.",
} as const;

/** Person structured data for Kyle Fry, founder of KasGate. */
export function founderPersonJsonLd(isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  return {
    "@context": "https://schema.org",
    "@type": "Person",
    "@id": FOUNDER_ID,
    name: "Kyle Fry",
    jobTitle: "Founder",
    url: absoluteUrl("/about", isTestnet),
    image: absoluteUrl(FOUNDER_PORTRAIT_PATH, isTestnet),
    worksFor: { "@id": ORGANIZATION_ID },
    sameAs: ["https://x.com/KyleKasGate"],
  };
}

/** AboutPage structured data for /about, tied to the founder and the KasGate organization. */
export function aboutPageJsonLd(isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  const url = absoluteUrl("/about", isTestnet);
  return {
    "@context": "https://schema.org",
    "@type": "AboutPage",
    "@id": `${url}#about`,
    url,
    name: ABOUT_SEO.title,
    description: ABOUT_SEO.description,
    isPartOf: { "@id": `${siteUrl(isTestnet)}/#website` },
    about: { "@id": ORGANIZATION_ID },
    mainEntity: { "@id": FOUNDER_ID },
  };
}
