import type { Metadata } from "next";
import Link from "next/link";
import { AiAgentsDiscovery } from "@/components/ai-agents-discovery";
import { McpOneLineSetup } from "@/components/mcp-one-line-setup";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, pageMetadata, siteUrl } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "Docs", socialTitle: "KasGate Docs",
  description: IS_TESTNET
    ? "KasGate how-to guides for sellers, merchants, and AI agents on Kaspa testnet-10."
    : "KasGate how-to guides for sellers, merchants, and AI agents on Kaspa mainnet.",
  path: "/docs",
});

const GUIDES: { href: string; title: string; body: string }[] = [
  { href: "/docs/pay", title: "KasGate Pay", body: "Accept payments with Pay Links, In Person POS, the one line HTML embed (auto.js), WooCommerce, and Shopify. Works with KasWare, Kastle, KaspaCom, and universal kaspa: QR for Kaspium, Tangem, Ledger, OneKey, and Kaspa NG. Get paid in Direct KAS, USDC, or USDT across supported chains, with automatic on chain confirmation and BIP 340 signed receipts." },
  { href: "/docs/woocommerce", title: "KasGate Pay for WooCommerce", body: "Step by step setup for store owners: install the plugin, connect your merchant API key and webhook, choose KAS, USDC, or USDT payouts, and test an order." },
  { href: "/docs/shopify", title: "KasGate Pay for Shopify", body: "Step by step setup for store owners: connect KasGate Pay as an offsite payment method, set up checkout branding, confirm orders through webhooks, and test on a development store." },
  {
    href: "/merchants",
    title: "Merchants Accepting KasGate",
    body: "A public, opt in showcase of stores that accept KasGate payments. Merchants list their store for free from the dashboard showcase tab, and every submission is reviewed before it appears. The machine readable list is GET /v1/merchants on the gateway.",
  },
  { href: "/quickstart", title: "Quickstart", body: "Sell a paid API, or call one from Python or JavaScript and pay in KAS." },
  { href: "/docs/any-language", title: "Any language via HTTP 402", body: "Call paid endpoints from cURL, Python, JS/TS, Go, Rust, C#, Java, PHP or Ruby with plain HTTP, plus OpenAPI 3.1 downloads for codegen." },
  { href: "/docs/channels", title: "Payment channels", body: "Pay for many calls with a single on-chain deposit, then close when you choose." },
  { href: "/docs/covenants", title: "Covenant upgrades", body: "Streaming micro-call vaults, KasRelay node staking vaults and covenant-bound KAS compute-credit vouchers, with live " + (IS_TESTNET ? "testnet-10" : "network") + " parameters." },
  { href: "/docs/reputation", title: "Seller reputation", body: "How a seller's score is earned, and how buyers filter by it." },
  {
    href: "/docs/kaspa-l1",
    title: "Kaspa L1 webhooks and pay per call APIs",
    body: "Real time signed HTTPS webhooks for Kaspa Layer 1 UTXO events (utxo.incoming, utxo.outgoing, utxo.confirmed), plus pay per call Kaspa UTXO and transaction decoder endpoints.",
  },
  {
    href: "/docs/directory",
    title: "Directory categories and utility pack",
    body: "The five directory categories (Kaspa, Market Data, Web Tools, Network & Security, Utilities) and the self hosted utility endpoints: URL screenshots and PDF renders, PDF to Markdown, domain security audits, RSS to JSON, and page metadata with sitemaps.",
  },
  {
    href: "/docs/kasrelay#pricing-abuse-resistance",
    title: "Pricing abuse resistance",
    body: "Price spike and Paused badges in the directory, price pinning headers for buyers and agents, and receipt backed disputes that feed reputation and temporary circuit breaking.",
  },
  { href: "/docs/kasrelay", title: "Selling Kaspa node access", body: "List your Kaspa node as a paid endpoint and show its health to buyers. KasRelay is live, and paid node calls use the 1.5% KasRelay fee." },
  { href: "/docs/metered-pricing", title: "Metered pricing", body: "Charge for what each call actually uses, up to a maximum you set." },
  { href: "/docs/private-402", title: "Private 402", body: "Encrypt request and response bodies between buyer and seller, so KasGate only relays ciphertext." },
  { href: "/docs/zk-receipts", title: "ZK receipts", body: "A research trial that commits a batch of receipts to one Merkle root; the proof is verified in a local dry run, not broadcast." },
  { href: "/docs/gatekeeper", title: "GateKeeper", body: "Paid Kaspa L1 intelligence endpoints, autonomous smart router, public canary health feed, spend caps and MCP tools." },
  { href: "/docs/mcp", title: "MCP server and agent wallet", body: "Connect Claude Desktop, Cursor, or ChatGPT to paid KasGate APIs with one command, and keep AI agent spending safe with per payment caps, a 24 hour daily cap, and an approved seller allowlist." },
  {
    href: "/docs/agent-budgets",
    title: "Agent budgets and one line MCP onboarding",
    body: "Scoped agent budget keys with per call, daily, and total spend caps, endpoint allowlists, expiry, and instant revoke, plus one line MCP setup for Claude Code, Cursor, and any MCP client.",
  },
  { href: "/docs/agent-keys", title: "Agent sub keys and earn and spend hooks", body: "Scoped, revocable agent sub keys that are separate from the owner treasury wallet, with per call and 24 hour limits, expiry, a seller allowlist, instant revocation, provenance signatures, and receipt bound earn hooks with a per agent accounting export." },
  { href: "/docs/mpp", title: "Machine Payments Protocol", body: "Pay GateKeeper calls with the standard Payment authentication scheme (method kaspa): read the 402 challenge, retry with a Payment credential, and verify the signed receipt. Works alongside x402 and k402." },
];

export default function DocsIndexPage() {
  const publicSiteUrl = siteUrl();
  const publicGatewayUrl = GATEWAY_PUBLIC_URL.startsWith("http://localhost")
    ? IS_TESTNET
      ? TESTNET_GATEWAY_URL
      : MAINNET_GATEWAY_URL
    : GATEWAY_PUBLIC_URL;

  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Docs</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        {IS_TESTNET
          ? "KasGate runs on Kaspa testnet-10. Payments use free testnet KAS, not real money."
          : "KasGate runs on Kaspa mainnet with real KAS. KasGate is non-custodial and never holds funds or private keys."}{" "}
        Start with the quickstart, then pick a guide.
      </p>
      <div className="mt-6 rounded-lg border border-kas-800/60 bg-kas-950/30 px-4 py-3 text-sm text-zinc-300">
        <span className="font-semibold text-kas-300">Non-custodial architecture:</span> KasGate never holds merchant or buyer funds or private keys. It has been internally red-teamed, and an independent third-party security audit is planned. Start with small amounts when testing a new integration.
      </div>

      <McpOneLineSetup className="mt-6" showDocsLink={false} />

      <section
        aria-labelledby="docs-conversion-tools-heading"
        className="card mt-6 min-w-0 border-zinc-800 bg-zinc-950/60 p-5"
        data-docs-conversion-tools=""
      >
        <h2 id="docs-conversion-tools-heading" className="text-base font-semibold text-zinc-100">
          Interactive onboarding and playground tools
        </h2>
        <ul className="mt-3 space-y-2 text-sm text-zinc-400">
          <li>
            <strong className="text-zinc-200">Directory Free Trial Playground:</strong>{" "}
            On <Link href="/directory" className="text-kas-300 hover:underline">/directory</Link>, any endpoint with free trial calls includes a one click Run Free Trial button backed by{" "}
            <code className="font-mono text-xs text-zinc-300">POST /v1/directory/{"{slug}"}/playground-trial</code>.
          </li>
          <li>
            <strong className="text-zinc-200">Interactive Checkout Preview:</strong>{" "}
            Store owners can click Preview Live Checkout on the homepage or{" "}
            <Link href="/pay" className="text-kas-300 hover:underline">/pay</Link> to inspect sample items, settlement rails, QR codes, and the non custodial settlement flow before signing up.
          </li>
          <li>
            <strong className="text-zinc-200">Guided merchant onboarding:</strong>{" "}
            New accounts on <Link href="/dashboard" className="text-kas-300 hover:underline">/dashboard</Link> see a three step setup checklist covering path selection, Kaspa receive address setup, and creating a first pay link or endpoint.
          </li>
        </ul>
      </section>

      <AiAgentsDiscovery siteUrl={publicSiteUrl} gatewayUrl={publicGatewayUrl} className="mt-6" />

      <ul className="mt-8 space-y-3">
        {GUIDES.map((g) => (
          <li key={g.href}>
            <Link href={g.href} className="card block p-4 transition hover:border-zinc-600">
              <span className="text-base font-medium text-zinc-100">{g.title}</span>
              <span className="mt-1 block text-sm text-zinc-400">{g.body}</span>
            </Link>
          </li>
        ))}
      </ul>

      <p className="mt-6 text-sm text-zinc-400" data-docs-seller-faq-link="">
        Selling with KasGate Pay and new to crypto?{" "}
        <Link href="/docs/pay#seller-faq" className="text-kas-400 hover:text-kas-300">
          Seller FAQ for stores new to crypto
        </Link>
        .
      </p>
    </div>
  );
}
