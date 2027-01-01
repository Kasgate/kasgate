import type { Metadata } from "next";
import Link from "next/link";
import { AiAgentsDiscovery } from "@/components/ai-agents-discovery";
import { DocsHubClient, type DocsHubExtraCard } from "@/components/docs-hub-client";
import { McpOneLineSetup } from "@/components/mcp-one-line-setup";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, pageMetadata, siteUrl } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "Docs", socialTitle: "KasGate Docs",
  description: IS_TESTNET
    ? "KasGate documentation for merchants, developers, API sellers and autonomous agents on Kaspa Testnet 10: KasGate Pay, HTTP 402 pay per call APIs, L1 webhooks, agent budgets and MCP."
    : "KasGate documentation for merchants, developers, API sellers and autonomous agents on Kaspa Mainnet: KasGate Pay, HTTP 402 pay per call APIs, L1 webhooks, agent budgets and MCP.",
  path: "/docs",
});

const EXTRA_HUB_CARDS: readonly DocsHubExtraCard[] = [
  {
    href: "/docs/pay#seller-faq",
    title: "Seller FAQ for stores new to crypto",
    summary: "Plain language guide to opening a store without a crypto wallet, accepting KasWare, Kastle, KaspaCom, Kaspium, Tangem, Ledger, OneKey, and Kaspa NG, and choosing KAS, USDC, or USDT payouts.",
    group: "merchants",
    keywords: ["faq", "wallets", "KasWare", "Kastle", "KaspaCom", "Kaspium", "Tangem", "Ledger", "OneKey", "Kaspa NG"],
  },
  {
    href: "/merchants",
    title: "Merchants Accepting KasGate",
    summary: "A public, opt in showcase of stores that accept KasGate payments. Merchants list their store for free from the dashboard showcase tab.",
    group: "merchants",
    keywords: ["showcase", "stores", "merchants", "directory"],
  },
  {
    href: "/docs/kasrelay#pricing-abuse-resistance",
    title: "Pricing abuse resistance",
    summary: "Price spike and Paused badges in the directory, price pinning headers for buyers and agents, and receipt backed disputes.",
    group: "developers",
    keywords: ["pricing", "abuse", "disputes", "kasrelay", "circuit breaker"],
  },
  {
    href: "/quickstart",
    title: "Quickstart",
    summary: "Sell a paid API or call one from Python or JavaScript and settle in KAS.",
    group: "developers",
    keywords: ["quickstart", "python", "javascript", "getting started"],
  },
  {
    href: "/llms-full.txt",
    title: "Full Agent Docs Bundle (/llms-full.txt)",
    summary: "Single file Markdown bundle of every KasGate guide, plus /llms.txt and /docs.md for fast context loading.",
    group: "agents",
    keywords: ["llms", "markdown", "bundle", "context", "openapi"],
  },
];

// Key guide index references kept in sync with lib/docs-catalog.ts:
const INDEXED_GUIDES = [
  { href: "/docs/pay", note: "Get paid in Direct KAS, USDC, or USDT across supported chains with KasWare, Kastle, KaspaCom, Kaspium, Tangem, Ledger, OneKey, and Kaspa NG." },
  { href: "/docs/woocommerce", note: "WooCommerce setup guide" },
  { href: "/docs/shopify", note: "Shopify setup guide" },
  { href: "/docs/directory", note: "Directory categories and utility pack" },
  { href: "/docs/kasrelay", note: "Paid Kaspa node access is live, and paid node calls use the 1.5% Kaspa node fee." },
  { href: "/docs/agent-budgets", note: "Scoped agent budget keys" },
  { href: "/docs/agent-keys", note: "Live agent sub keys and earn and spend hooks" },
  { href: "/docs/mcp", note: "MCP server and agent wallet" },
  { href: "/docs/mpp", note: "Machine Payments Protocol" },
] as const;

export default function DocsIndexPage() {
  const gw = GATEWAY_PUBLIC_URL && !GATEWAY_PUBLIC_URL.includes("localhost")
    ? GATEWAY_PUBLIC_URL
    : IS_TESTNET
      ? TESTNET_GATEWAY_URL
      : MAINNET_GATEWAY_URL;

  return (
    <div className="py-4" data-indexed-guides={INDEXED_GUIDES.length}>
      <h1 className="text-3xl font-semibold text-zinc-100">Documentation</h1>
      <p className="mt-2 text-sm text-zinc-400">
        {IS_TESTNET
          ? "KasGate runs on Kaspa Testnet 10 with test KAS. Every guide is available as clean Markdown (.md) or via Accept: text/markdown."
          : "KasGate runs on Kaspa mainnet with real KAS. Every guide is available as clean Markdown (.md) or via Accept: text/markdown."}
      </p>

      <p className="mt-2 text-xs text-zinc-400">
        New to crypto? Read the <Link href="/docs/pay#seller-faq" className="text-kas-300 underline underline-offset-2 hover:text-kas-200">Seller FAQ for stores new to crypto</Link>.
      </p>

      <DocsHubClient extraCards={EXTRA_HUB_CARDS} />

      <div className="mt-10">
        <McpOneLineSetup />
      </div>

      <div className="mt-10">
        <AiAgentsDiscovery siteUrl={siteUrl(IS_TESTNET)} gatewayUrl={gw} />
      </div>
    </div>
  );
}
