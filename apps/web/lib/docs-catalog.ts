import { IS_TESTNET } from "./config";

export type DocsGroupId = "merchants" | "developers" | "agents";

export interface DocsGuideEntry {
  slug: string;
  href: string;
  title: string;
  shortTitle: string;
  group: DocsGroupId;
  summary: string;
  keywords: readonly string[];
}

export interface DocsGroup {
  id: DocsGroupId;
  title: string;
  description: string;
}

export const DOCS_GROUPS: readonly DocsGroup[] = [
  {
    id: "merchants",
    title: "Merchants",
    description: "Accept Kaspa and auto settled stablecoins in your store, checkout, or in person counter.",
  },
  {
    id: "developers",
    title: "Developers & API Sellers",
    description: "Monetize HTTP APIs, verify Kaspa L1 events, and integrate pay per call endpoints in any language.",
  },
  {
    id: "agents",
    title: "Autonomous Agents",
    description: "Connect MCP clients in one line, enforce scoped spend caps, and use machine readable protocols.",
  },
];

export const DOCS_GUIDES: readonly DocsGuideEntry[] = [
  {
    slug: "pay",
    href: "/docs/pay",
    title: "KasGate Pay",
    shortTitle: "KasGate Pay",
    group: "merchants",
    summary: "Accept payments with Pay Links, In Person POS, the one line HTML embed (auto.js), WooCommerce, and Shopify. Settle in Direct KAS, USDC, or USDT with automatic on chain confirmation and BIP 340 signed receipts.",
    keywords: ["checkout", "pay links", "pos", "auto.js", "stablecoin", "usdc", "usdt", "kas", "receipts", "store", "merchant"],
  },
  {
    slug: "woocommerce",
    href: "/docs/woocommerce",
    title: "KasGate Pay for WooCommerce",
    shortTitle: "WooCommerce",
    group: "merchants",
    summary: "Step by step setup for store owners: install the plugin, connect your merchant API key and webhook, choose KAS, USDC, or USDT payouts, and test an order.",
    keywords: ["wordpress", "woocommerce", "plugin", "ecommerce", "store", "webhook"],
  },
  {
    slug: "shopify",
    href: "/docs/shopify",
    title: "KasGate Pay for Shopify",
    shortTitle: "Shopify",
    group: "merchants",
    summary: "Step by step setup for store owners: connect KasGate Pay as an offsite payment method, configure checkout branding, confirm orders through webhooks, and test on a development store.",
    keywords: ["shopify", "ecommerce", "store", "checkout", "webhook"],
  },
  {
    slug: "gatekeeper",
    href: "/docs/gatekeeper",
    title: "GateKeeper HTTP 402",
    shortTitle: "GateKeeper 402",
    group: "developers",
    summary: "How HTTP 402 Payment Required works on Kaspa: challenge headers, payment settlement, prepaid vaults for micro calls, and signed receipts.",
    keywords: ["402", "http", "gatekeeper", "pay per call", "prepaid", "seller", "proxy"],
  },
  {
    slug: "directory",
    href: "/docs/directory",
    title: "Directory categories and utility pack",
    shortTitle: "Directory & Utilities",
    group: "developers",
    summary: "The five directory categories (Kaspa, Market Data, Web Tools, Network & Security, Utilities) and self hosted utility endpoints: URL screenshots, PDF to Markdown, domain security audits, RSS to JSON, and page metadata.",
    keywords: ["directory", "categories", "screenshot", "pdf", "markdown", "rss", "domain security", "metadata", "utilities"],
  },
  {
    slug: "kaspa-l1",
    href: "/docs/kaspa-l1",
    title: "Kaspa L1 webhooks and pay per call APIs",
    shortTitle: "Kaspa L1 & Webhooks",
    group: "developers",
    summary: "Real time signed HTTPS webhooks for Kaspa Layer 1 UTXO events (utxo.incoming, utxo.outgoing, utxo.confirmed), plus pay per call Kaspa UTXO and transaction decoder endpoints.",
    keywords: ["kaspa", "l1", "utxo", "webhooks", "tx decode", "hmac", "transactions"],
  },
  {
    slug: "any-language",
    href: "/docs/any-language",
    title: "Any language via HTTP 402",
    shortTitle: "Any Language",
    group: "developers",
    summary: "Call paid endpoints from cURL, Python, JavaScript, TypeScript, Go, Rust, C#, Java, PHP, or Ruby with plain HTTP, plus OpenAPI 3.1 downloads for codegen.",
    keywords: ["curl", "python", "javascript", "typescript", "go", "rust", "java", "php", "ruby", "openapi"],
  },
  {
    slug: "metered-pricing",
    href: "/docs/metered-pricing",
    title: "Metered pricing",
    shortTitle: "Metered Pricing",
    group: "developers",
    summary: "Charge per token, byte, or compute unit by returning actual usage headers from your upstream API with prepaid reserve and refund.",
    keywords: ["metered", "usage", "tokens", "variable pricing", "prepaid"],
  },
  {
    slug: "kasrelay",
    href: "/docs/kasrelay",
    title: "Selling Kaspa node access",
    shortTitle: "KasRelay",
    group: "developers",
    summary: "List your Kaspa node as a paid endpoint, publish live node health to buyers, and review pricing abuse resistance badges and dispute rules.",
    keywords: ["kasrelay", "node", "rpc", "grpc", "pricing abuse", "disputes", "health"],
  },
  {
    slug: "reputation",
    href: "/docs/reputation",
    title: "Seller reputation",
    shortTitle: "Seller Reputation",
    group: "developers",
    summary: "How a seller score is earned from settled paid calls and distinct payers, and how buyers inspect reliability before calling.",
    keywords: ["reputation", "score", "trust", "sellers", "catalog"],
  },
  {
    slug: "channels",
    href: "/docs/channels",
    title: "Payment channels",
    shortTitle: "Payment Channels",
    group: "developers",
    summary: "Pay for many calls with a single on chain deposit on Testnet 10, then settle when you close the channel.",
    keywords: ["channels", "streaming", "deposit", "testnet", "micro calls"],
  },
  {
    slug: "covenants",
    href: "/docs/covenants",
    title: "Covenant upgrades",
    shortTitle: "Covenants",
    group: "developers",
    summary: "Streaming micro call vaults, KasRelay node staking vaults, and covenant bound KAS compute credit vouchers on " + (IS_TESTNET ? "Testnet 10" : "Testnet 10 (preview)") + ".",
    keywords: ["covenants", "vaults", "staking", "vouchers", "kcc20", "testnet"],
  },
  {
    slug: "private-402",
    href: "/docs/private-402",
    title: IS_TESTNET ? "Private 402 (Testnet 10)" : "Private 402 (Testnet 10 only)",
    shortTitle: IS_TESTNET ? "Private 402 (Testnet 10)" : "Private 402 (Testnet 10 only)",
    group: "developers",
    summary: "Encrypt request and response payloads end to end between buyer and seller so the gateway cannot read API bodies.",
    keywords: ["privacy", "encryption", "e2e", "private402", "confidential"],
  },
  {
    slug: "zk-receipts",
    href: "/docs/zk-receipts",
    title: "ZK receipts",
    shortTitle: "ZK Receipts",
    group: "developers",
    summary: "Prove that a paid call settled without revealing the buyer address or transaction id in a local dry run research preview.",
    keywords: ["zk", "zero knowledge", "receipts", "proof", "privacy"],
  },
  {
    slug: "mcp",
    href: "/docs/mcp",
    title: "MCP server and agent wallet",
    shortTitle: "MCP Server",
    group: "agents",
    summary: "Connect Claude Code, Cursor, or any MCP client in one line with @kasgate/mcp-server and a local self custodial wallet stored at ~/.kasgate/ with 0600 permissions.",
    keywords: ["mcp", "claude", "cursor", "wallet", "npx", "tools", "autonomous", "agents"],
  },
  {
    slug: "agent-budgets",
    href: "/docs/agent-budgets",
    title: "Agent Budgets and One Line MCP Onboarding",
    shortTitle: "Agent Budgets",
    group: "agents",
    summary: "Issue scoped kgb_ budget keys with per call, daily, and total KAS caps, restrict allowed endpoint slugs, and combine server enforcement with local client caps.",
    keywords: ["budgets", "kgb", "spend cap", "daily limit", "revoke", "mcp", "keys", "agents"],
  },
  {
    slug: "agent-keys",
    href: "/docs/agent-keys",
    title: "Agent sub keys and earn and spend hooks",
    shortTitle: "Agent Sub Keys",
    group: "agents",
    summary: "Delegate scoped credentials to autonomous workers and wire earn and spend loops so agents fund their own API calls.",
    keywords: ["sub keys", "hooks", "earn", "spend", "delegation", "agents"],
  },
  {
    slug: "mpp",
    href: "/docs/mpp",
    title: "Machine Payments Protocol",
    shortTitle: "MPP Kaspa",
    group: "agents",
    summary: "Use the HTTP Authentication Payment scheme with method=kaspa for standards based machine to machine challenges, receipts, and prepaid settlement.",
    keywords: ["mpp", "machine payments", "httpauth", "payment", "protocol", "agents"],
  },
];

export const DOCS_GUIDE_MAP: ReadonlyMap<string, DocsGuideEntry> = new Map(DOCS_GUIDES.map((g) => [g.slug, g]));

export function getGuidesByGroup(group: DocsGroupId): readonly DocsGuideEntry[] {
  return DOCS_GUIDES.filter((g) => g.group === group);
}
