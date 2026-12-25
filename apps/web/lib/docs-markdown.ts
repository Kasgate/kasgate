import { IS_TESTNET } from "./config";
import { DOCS_GROUPS, DOCS_GUIDES, getGuidesByGroup } from "./docs-catalog";
import {
  MAINNET_API_URL,
  MAINNET_GATEWAY_URL,
  MAINNET_SITE_URL,
  TESTNET_GATEWAY_URL,
  TESTNET_SITE_URL,
  llmsTxt,
} from "./seo";

const FENCE = "```";

export const DOC_SLUGS: readonly string[] = DOCS_GUIDES.map((g) => g.slug);

const VALID_SLUGS = new Set<string>(DOC_SLUGS);

/**
 * Normalizes /docs, /docs/, /docs.md, /docs/<slug>, /docs/<slug>.md -> "/docs" or "/docs/<slug>".
 * Returns null for unknown paths so callers can answer 404 cleanly.
 */
export function normalizeDocPath(rawPath: string): string | null {
  const noQuery = rawPath.split("?")[0] ?? "";
  const cleaned = (noQuery.split("#")[0] ?? "").replace(/\/+$/, "") || "/";
  if (cleaned === "/docs" || cleaned === "/docs.md") return "/docs";
  if (!cleaned.startsWith("/docs/")) return null;
  const rest = cleaned.slice("/docs/".length);
  if (rest.includes("/")) return null;
  const slug = rest.endsWith(".md") ? rest.slice(0, -3) : rest;
  if (!VALID_SLUGS.has(slug)) return null;
  return "/docs/" + slug;
}

/**
 * Returns true iff the HTTP Accept header explicitly prefers text/markdown over text/html.
 * Normal browser Accept headers (text/html, application/xhtml+xml, wildcard) always return false.
 */
export function prefersMarkdown(acceptHeader: string | null | undefined): boolean {
  if (!acceptHeader) return false;
  let mdQ = -1;
  let htmlQ = -1;
  for (const part of acceptHeader.split(",")) {
    const pieces = part.trim().split(";").map((s) => s.trim());
    const media = (pieces[0] ?? "").toLowerCase();
    if (media !== "text/markdown" && media !== "text/html") continue;
    let q = 1;
    for (const param of pieces.slice(1)) {
      const m = /^q=([0-9.]+)$/i.exec(param);
      if (m) {
        const parsed = Number(m[1]);
        if (Number.isFinite(parsed)) q = parsed;
      }
    }
    if (media === "text/markdown") mdQ = Math.max(mdQ, q);
    if (media === "text/html") htmlQ = Math.max(htmlQ, q);
  }
  return mdQ > 0 && mdQ >= htmlQ;
}

interface NetEnv {
  isTestnet: boolean;
  site: string;
  gw: string;
  network: string;
  prefix: string;
  networkName: string;
  samplePdf: string;
  sampleFeed: string;
  sampleAddr: string;
  sampleTxid: string;
}

function netEnv(isTestnet: boolean): NetEnv {
  const site = isTestnet ? TESTNET_SITE_URL : MAINNET_SITE_URL;
  const gw = isTestnet ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL;
  return {
    isTestnet,
    site,
    gw,
    network: isTestnet ? "kaspa:testnet-10" : "kaspa:mainnet",
    prefix: isTestnet ? "kaspatest:" : "kaspa:",
    networkName: isTestnet ? "Kaspa Testnet 10" : "Kaspa Mainnet",
    samplePdf: site + "/sample.pdf",
    sampleFeed: site + "/feed.xml",
    sampleAddr: isTestnet
      ? "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
      : "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5",
    sampleTxid: isTestnet
      ? "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8"
      : "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8",
  };
}

function renderDocsIndexMarkdown(env: NetEnv): string {
  const lines: string[] = [
    "# KasGate Documentation (" + env.networkName + ")",
    "",
    "> Non custodial merchant checkout (KasGate Pay) and HTTP 402 pay per call APIs (GateKeeper) on " + env.networkName + ".",
    "",
    "- Website: " + env.site,
    "- Gateway: " + env.gw,
    "- Network: " + env.network + " (address prefix `" + env.prefix + "`)",
    "- Full docs bundle: " + env.site + "/llms-full.txt",
    "- Short index: " + env.site + "/llms.txt",
    "- OpenAPI 3.1: " + env.site + "/openapi.json and " + env.site + "/openapi.yaml",
    "",
    "Every guide is available as clean Markdown by appending `.md` or sending `Accept: text/markdown`.",
    "",
  ];

  for (const group of DOCS_GROUPS) {
    lines.push("## " + group.title, "", group.description, "");
    for (const guide of getGuidesByGroup(group.id)) {
      lines.push("- [" + guide.title + "](" + env.site + guide.href + ".md): " + guide.summary);
    }
    lines.push("");
  }

  return lines.join("\n");
}

function renderGuideMarkdown(slug: string, env: NetEnv): string | null {
  switch (slug) {
    case "pay":
      return [
        "# KasGate Pay (" + env.networkName + ")",
        "",
        "Non custodial Kaspa checkout for stores, online checkouts, and in person counters. Buyers pay in KAS on Kaspa L1 while merchants choose to receive Direct KAS or auto settled USDC or USDT.",
        "",
        "## Live Settlement Rails",
        "",
        "- Direct KAS: buyer pays KAS on Kaspa L1 straight to the merchant address. Protocol fee 0.75% on orders from 26.67 KAS (0% below 26.67 KAS).",
        "- USDC (Base): buyer pays KAS; merchant receives USDC on Base (0% on chain protocol fee).",
        "- USDT (Base): buyer pays KAS; merchant receives USDT on Base (0% on chain protocol fee).",
        "- USDT (BNB): buyer pays KAS; merchant receives USDT on BNB (0% on chain protocol fee).",
        "- USDT (Solana): buyer pays KAS; merchant receives USDT on Solana (0% on chain protocol fee).",
        env.isTestnet
          ? "- kUSDT (Kaspa): experimental on Kaspa Testnet 10 only via KCC 20 covenant with 6 decimals."
          : "- kUSDT (Kaspa): available on Testnet 10 only and gated on Mainnet.",
        "",
        "## One Line Embed (auto.js)",
        "",
        FENCE + "html",
        '<script src="' + env.site + '/pay/v1/auto.js" data-merchant="YOUR_MERCHANT_ID"></script>',
        FENCE,
        "",
        "## Supported Wallets and Receipts",
        "",
        "- Browser wallets: KasWare, Kastle, KaspaCom.",
        "- Universal `kaspa:` QR and address copy: Kaspium, Tangem, Ledger, OneKey, and Kaspa NG.",
        "- Receipts: every settled payment issues a BIP 340 signed receipt verifiable against `" + env.gw + "/.well-known/kasgate-keys.json`, plus buyer 25 column tax CSV and printable PDF.",
        "",
        "## Helpful Links",
        "",
        "- Product page: " + env.site + "/pay",
        "- Get started: " + env.site + "/onboarding",
        "- WooCommerce guide: " + env.site + "/docs/woocommerce.md",
        "- Shopify guide: " + env.site + "/docs/shopify.md",
      ].join("\n");

    case "woocommerce":
      return [
        "# KasGate Pay for WooCommerce (" + env.networkName + ")",
        "",
        "Accept Kaspa and auto settled USDC or USDT directly in your WooCommerce store with zero custody.",
        "",
        "## Setup Steps",
        "",
        "1. Create a merchant account at " + env.site + "/onboarding and generate a merchant API key in your dashboard.",
        "2. Install and activate the KasGate Pay WooCommerce plugin.",
        "3. In WooCommerce Settings > Payments > KasGate Pay, enter your merchant API key and gateway URL (`" + env.gw + "`).",
        "4. Copy the webhook signing secret from the plugin settings into your KasGate dashboard webhook tab.",
        "5. Choose your preferred payout rail (Direct KAS, USDC on Base, USDT on Base, USDT on BNB, or USDT on Solana) and run a test order.",
      ].join("\n");

    case "shopify":
      return [
        "# KasGate Pay for Shopify (" + env.networkName + ")",
        "",
        "Connect KasGate Pay as an offsite checkout method for your Shopify store with automatic webhook order confirmation.",
        "",
        "## Setup Steps",
        "",
        "1. Open a KasGate merchant account at " + env.site + "/onboarding and save your payout destination.",
        "2. Configure KasGate Pay checkout branding and return URLs in your dashboard.",
        "3. Connect your Shopify store webhook handler to verify KasGate HMAC signatures and mark orders paid on settlement.",
        "4. Verify an end to end order on a development store before enabling live traffic.",
      ].join("\n");

    case "gatekeeper":
      return [
        "# GateKeeper HTTP 402 (" + env.networkName + ")",
        "",
        "GateKeeper turns any HTTP API into a pay per call endpoint settled in KAS on " + env.networkName + ".",
        "",
        "## How HTTP 402 Works",
        "",
        "1. A client calls `" + env.gw + "/p/<slug>` without payment.",
        "2. GateKeeper returns `402 Payment Required` with the exact KAS amount, recipient address, fee breakdown, and challenge details.",
        "3. Calls of 20 KAS or more settle directly on Kaspa L1; micro calls below 20 KAS settle through prepaid vaults for instant sub second access.",
        "4. The client retries with payment proof and receives the upstream response plus a signed receipt.",
        "",
        "## Trust Guarantees",
        "",
        "- Free trials: eligible endpoints let callers run free trial calls with no wallet before funding.",
        "- Failed delivery auto credits: nothing is charged if the upstream API fails to deliver a response.",
        "",
        "## Listing Your API",
        "",
        "- Guided seller flow: " + env.site + "/sell",
        "- Directory: " + env.site + "/directory",
        "- OpenAPI 3.1: " + env.site + "/openapi.json",
      ].join("\n");

    case "directory":
      return [
        "# Directory Categories and Utility Pack (" + env.networkName + ")",
        "",
        "The KasGate Directory organizes pay per call APIs into five categories: Kaspa, Market Data, Web Tools, Network & Security, and Utilities.",
        "",
        "## Machine Readable Directory",
        "",
        "- JSON catalog: `" + env.gw + "/v1/directory`",
        "- Directory manifest: `" + env.site + "/directory/manifest.json`",
        "- Interactive browser playground: `" + env.site + "/directory`",
        "",
        "## Self Hosted Utility Pack Examples",
        "",
        FENCE + "bash",
        'curl "' + env.gw + '/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800"',
        'curl "' + env.gw + '/p/pdf-to-markdown?url=' + env.samplePdf + '&max_pages=25"',
        'curl "' + env.gw + '/p/domain-security?domain=kasgate.app"',
        'curl "' + env.gw + '/p/rss-to-json?url=' + env.sampleFeed + '&limit=20"',
        'curl "' + env.gw + '/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50"',
        FENCE,
        "",
        "Optional query parameters include `full_page=true` on `url-screenshot` and `dkim_selector` on `domain-security`.",
      ].join("\n");

    case "kaspa-l1":
      return [
        "# Kaspa L1 Webhooks and Pay Per Call APIs (" + env.networkName + ")",
        "",
        "Subscribe to real time signed HTTPS webhooks for Kaspa Layer 1 UTXO activity and query pay per call Kaspa UTXO and transaction decoder APIs.",
        "",
        "## Webhook Events",
        "",
        "- `utxo.incoming`: triggered when a new UTXO arrives at a watched `" + env.prefix + "` address.",
        "- `utxo.outgoing`: triggered when a UTXO is spent from a watched address.",
        "- `utxo.confirmed`: triggered when a transaction reaches confirmation threshold.",
        "- Every delivery includes an HMAC SHA256 signature header so receivers can verify authenticity.",
        "",
        "## Pay Per Call Kaspa L1 Endpoints",
        "",
        FENCE + "bash",
        'curl "' + env.gw + '/p/kaspa-utxos?address=' + env.sampleAddr + '"',
        'curl "' + env.gw + '/p/kaspa-tx-decode?txid=' + env.sampleTxid + '"',
        FENCE,
        "",
        "Manage subscriptions in `" + env.site + "/dashboard?tab=l1-webhooks`.",
      ].join("\n");

    case "any-language":
      return [
        "# Call KasGate in Any Language via HTTP 402 (" + env.networkName + ")",
        "",
        "Any HTTP client in cURL, Python, JavaScript, TypeScript, Go, Rust, C#, Java, PHP, or Ruby can call paid GateKeeper endpoints without a proprietary SDK.",
        "",
        "## Probe a Paid Endpoint",
        "",
        FENCE + "bash",
        "curl -i " + env.gw + "/p/kaspa-network",
        FENCE,
        "",
        "## Code Generation Specs",
        "",
        "- OpenAPI JSON: " + env.site + "/openapi.json",
        "- OpenAPI YAML: " + env.site + "/openapi.yaml",
        "- Gateway base URL: " + env.gw,
      ].join("\n");

    case "metered-pricing":
      return [
        "# Metered Pricing (" + env.networkName + ")",
        "",
        "Metered endpoints reserve a maximum per call amount from the caller prepaid balance, call your upstream API, and settle only the actual usage reported by your response headers (refunding any unused reserve immediately).",
        "",
        "## How It Works",
        "",
        "1. Configure an endpoint with metered pricing and a max reserve cap in your seller dashboard.",
        "2. Return the actual consumed units or sompi in the response metering header.",
        "3. GateKeeper settles the exact consumed amount and credits the unused difference back to the caller balance.",
      ].join("\n");

    case "kasrelay":
      return [
        "# Selling Kaspa Node Access with KasRelay (" + env.networkName + ")",
        "",
        "List your Kaspa node as a paid endpoint, publish live block sync health badges to buyers, and earn KAS per call (1.5% KasRelay protocol fee).",
        "",
        "## Pricing Abuse Resistance",
        "",
        "- Price spike warnings and Paused badges surface abrupt price changes in the directory.",
        "- Buyers and autonomous agents can send price pinning headers to refuse calls that exceed their expected sompi ceiling.",
        "- Receipt backed disputes feed seller reputation and automatic temporary circuit breaking.",
      ].join("\n");

    case "reputation":
      return [
        "# Seller Reputation (" + env.networkName + ")",
        "",
        "Seller reputation scores (0 to 100) reflect verified paid call success rate, distinct payers over 30 days, and seller tenure.",
        "",
        "## Inspecting Reputation",
        "",
        FENCE + "bash",
        "curl " + env.gw + "/v1/directory",
        FENCE,
        "",
        "New sellers start without a numeric score until enough distinct payers complete settled calls.",
      ].join("\n");

    case "channels":
      return [
        "# Payment Channels (" + env.networkName + ")",
        "",
        "Payment channels let a buyer fund one on chain deposit and pay for many sequential API calls before closing the channel.",
        "",
        "## Network Availability",
        "",
        "- Payment channels are live on Kaspa Testnet 10 (`https://gw-testnet.kasgate.app/v1/channels/params?slug=kaspa-network`).",
        "- Mainnet payment channels remain gated while the live Testnet 10 rollout matures.",
        "",
        FENCE + "bash",
        'curl "https://gw-testnet.kasgate.app/v1/channels/params?slug=kaspa-network"',
        FENCE,
      ].join("\n");

    case "covenants":
      return [
        "# Covenant Upgrades (Testnet 10 Only)",
        "",
        "KasGate covenant upgrades cover streaming micro call vaults, KasRelay node staking vaults, and covenant bound compute credit vouchers.",
        "",
        "## Availability",
        "",
        "- Covenant features are available on Kaspa Testnet 10 only until Kaspa Mainnet covenant activation.",
        "- Live Testnet 10 parameters endpoint: `https://gw-testnet.kasgate.app/v1/covenants/params`.",
        "",
        FENCE + "bash",
        "curl https://gw-testnet.kasgate.app/v1/covenants/params",
        FENCE,
      ].join("\n");

    case "private-402":
      return [
        "# Private 402 (" + env.networkName + ")",
        "",
        "Private 402 encrypts request and response bodies end to end between buyer and seller using the seller published public key so the gateway relays ciphertext only.",
        "",
        "## What Is Hidden vs Visible",
        "",
        "- Hidden from the gateway: request parameters, request body, and upstream response body.",
        "- Visible for settlement: endpoint slug, HTTP 402 payment amount, and on chain or prepaid settlement proof.",
      ].join("\n");

    case "zk-receipts":
      return [
        "# ZK Receipts (Research Trial)",
        "",
        "ZK receipts demonstrate how a caller can prove a paid API call settled for an endpoint without disclosing the underlying buyer address or transaction id.",
        "",
        "This feature is currently a local dry run research preview.",
      ].join("\n");

    case "mcp":
      return [
        "# MCP Server and Agent Wallet (" + env.networkName + ")",
        "",
        "Give Claude Code, Cursor, or any MCP client access to KasGate pay per call APIs, free trials, and local self custodial KAS payments in one command.",
        "",
        "## One Line Setup",
        "",
        "Claude Code:",
        "",
        FENCE + "bash",
        "claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest",
        FENCE,
        "",
        "Cursor or generic MCP client:",
        "",
        FENCE + "bash",
        "npx -y @kasgate/mcp-server",
        FENCE,
        "",
        "## Local Wallet Security",
        "",
        "- On first run, the MCP server initializes a local wallet under `~/.kasgate/` with strict `0600` file permissions.",
        "- Your private key never leaves your machine.",
        "- Eligible directory endpoints can be tested free with no wallet before funding.",
      ].join("\n");

    case "agent-budgets":
      return [
        "# Agent Budgets and One Line MCP Onboarding (" + env.networkName + ")",
        "",
        "Issue scoped `kgb_` agent budget keys from `" + env.site + "/dashboard?tab=agent-budgets` so autonomous workers can pay for APIs within strict server enforced limits.",
        "",
        "## Budget Controls",
        "",
        "- Per call cap (`max_per_call_sompi`)",
        "- Daily spend limit (`daily_limit_sompi`)",
        "- Lifetime total limit (`total_limit_sompi`)",
        "- Optional endpoint allowlist (`allowed_endpoint_slugs`)",
        "- Optional expiration timestamp (`expires_at`) and one click instant revoke",
        "",
        "## Environment Variables",
        "",
        FENCE + "bash",
        'export KASGATE_AGENT_BUDGET_KEY="kgb_your_scoped_key"',
        'export KASGATE_MAX_PER_CALL_KAS="0.5"',
        'export KASGATE_DAILY_LIMIT_KAS="5"',
        FENCE,
        "",
        "Combine server side budget keys with local client caps for defense in depth.",
      ].join("\n");

    case "agent-keys":
      return [
        "# Agent Sub Keys and Earn and Spend Hooks (" + env.networkName + ")",
        "",
        "Create scoped sub keys for autonomous agents and connect earn and spend hooks so services can receive KAS revenue and pay downstream HTTP 402 APIs automatically.",
        "",
        "For bounded spending limits with one click revocation, also see `" + env.site + "/docs/agent-budgets.md`.",
      ].join("\n");

    case "mpp":
      return [
        "# Machine Payments Protocol (method=kaspa) (" + env.networkName + ")",
        "",
        "GateKeeper implements the Machine Payments Protocol (`WWW-Authenticate: Payment` / `Authorization: Payment`) with `method=\"kaspa\"` alongside native HTTP 402 headers.",
        "",
        "## Key Endpoints",
        "",
        "- Gateway base: " + env.gw,
        "- Mainnet API: " + MAINNET_API_URL,
        "- Discovery catalog: " + env.gw + "/v1/directory",
        "- OpenAPI 3.1: " + env.site + "/openapi.json",
      ].join("\n");

    default:
      return null;
  }
}

const DOC_SLUG_RE = /^[a-z0-9-]+$/;

/**
 * Resolves a single path segment used by /api/docs-markdown/<slug>.
 * "index" maps to /docs, any other segment maps to /docs/<slug>.
 * Returns null for malformed segments (anything outside [a-z0-9-]) and unknown slugs.
 */
export function getDocMarkdownForSlug(slug: string, isTestnet: boolean = IS_TESTNET): string | null {
  let decoded = slug;
  try {
    decoded = decodeURIComponent(slug);
  } catch {
    return null;
  }
  if (!DOC_SLUG_RE.test(decoded)) return null;
  if (decoded === "index") return getDocMarkdown("/docs", isTestnet);
  if (!VALID_SLUGS.has(decoded)) return null;
  return getDocMarkdown("/docs/" + decoded, isTestnet);
}

/** Shared HTTP response for Markdown docs routes: 200 Markdown, or 404 plain text. */
export function docsMarkdownResponse(markdown: string | null): Response {
  if (markdown === null) {
    return new Response("Not Found\n", {
      status: 404,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "no-store",
        Vary: "Accept",
        "X-Content-Type-Options": "nosniff",
      },
    });
  }
  return new Response(markdown, {
    status: 200,
    headers: {
      "Content-Type": "text/markdown; charset=utf-8",
      "Cache-Control": "public, max-age=300, stale-while-revalidate=600",
      Vary: "Accept",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/** Returns clean, network-aware Markdown for /docs or any /docs/<slug> page, or null if unknown. */
export function getDocMarkdown(rawPath: string, isTestnet: boolean = IS_TESTNET): string | null {
  const normalized = normalizeDocPath(rawPath);
  if (!normalized) return null;
  const env = netEnv(isTestnet);
  if (normalized === "/docs") return renderDocsIndexMarkdown(env);
  const slug = normalized.slice("/docs/".length);
  return renderGuideMarkdown(slug, env);
}

/** Complete network-aware documentation bundle published at /llms-full.txt. */
export function llmsFullTxt(isTestnet: boolean = IS_TESTNET): string {
  const env = netEnv(isTestnet);
  const sections: string[] = [
    llmsTxt(isTestnet).trim(),
    "",
    "---",
    "",
    renderDocsIndexMarkdown(env).trim(),
  ];

  for (const guide of DOCS_GUIDES) {
    const md = renderGuideMarkdown(guide.slug, env);
    if (md) {
      sections.push("", "---", "", md.trim());
    }
  }

  return sections.join("\n") + "\n";
}
