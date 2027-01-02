import { Activity, Server, ArrowRight, Bot, ChevronDown, ExternalLink, FileSpreadsheet, Gauge, Hexagon, Layers, Lock, ShieldCheck, Terminal, Wallet, Zap } from "lucide-react";
import Link from "next/link";
import { AiAgentsDiscovery } from "@/components/ai-agents-discovery";
import { BlockDagBackground } from "@/components/blockdag-background";
import { CodeBlock } from "@/components/code-block";
import { FaucetBox } from "@/components/faucet-box";
import { HowItWorksSwitcher } from "@/components/how-it-works-switcher";
import { JsonLd } from "@/components/json-ld";
import { McpOneLineSetup } from "@/components/mcp-one-line-setup";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { NetworkSwitchLink } from "@/components/mobile-nav";
import { NetworkPill } from "@/components/site-chrome";
import { TrustGuarantees } from "@/components/trust-guarantees";
import { TryItNow } from "@/components/try-it-now";
import { ADDRESS_PREFIX, DEMO_ENDPOINT_SLUG, GATEWAY_PUBLIC_URL, IS_TESTNET, KASPA_NETWORK, KASWARE_URL, NETWORK_LABEL, TESTNET_FAUCET_URL } from "@/lib/config";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, pageMetadata, organizationJsonLd, siteUrl, webSiteJsonLd } from "@/lib/seo";
import { getLatestSettlementUrl } from "@/lib/server/gateway";
import { curlCreateEndpoint, curlRegisterMerchant } from "@/lib/snippets";

export const dynamic = "force-dynamic";

export const metadata = pageMetadata({
  title: "For developers and AI agents",
  description: "Integrate Kaspa payments, connect AI agents through MCP, and sell paid access to your API. The Payment Layer for Humans and AI. Powered by Kaspa.",
  path: "/developers",
});

const PRODUCTS = [
  {
    id: "gatekeeper",
    name: "GateKeeper / 402",
    badge: "LIVE",
    badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]",
    accent: true,
    body: "Pay per call metering and HTTP 402 micropayments for APIs and agents.",
    href: "/gatekeeper",
    cta: "Explore GateKeeper →",
  },
  {
    id: "kasgate-pay",
    name: "KasGate Pay",
    badge: "LIVE",
    badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]",
    accent: false,
    body: "Instant merchant checkout in KAS, USDC, and USDT across Pay Links, In Person POS, WooCommerce, and Shopify, with direct wallet settlement.",
    href: "/pay",
    cta: "Explore KasGate Pay →",
  },
  {
    id: "kasrelay",
    name: "KasRelay",
    badge: "LIVE",
    badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]",
    accent: false,
    body: "Per call Kaspa node access with health checks is live via HTTP 402 at the 1.5% KasRelay fee, with proof of delivery receipts, safe retries and routed discovery for agents.",
    href: "/docs/kasrelay",
    cta: "View specs →",
  },
] as const;

const FEATURES = [
  { icon: Zap, title: "60 second, zero code onboarding", body: "Add your API URL, set a price in KAS, and get a paid link to share with customers. Your API stays as it is." },
  { icon: Lock, title: "Non custodial by design", body: "Each paid call is one Kaspa transaction: your share straight to your address, the 1.0% platform fee to the treasury. We never hold your funds." },
  { icon: Bot, title: "Built for agents", body: "x402 style HTTP 402 handshake plus a public directory and machine readable manifest that agents can crawl." },
  { icon: FileSpreadsheet, title: "Tax ready ledger", body: "Every settlement records KAS and the USD value at settlement. Export a CSV for your accountant in one click." },
  { icon: Gauge, title: "Live analytics", body: "Daily revenue, per endpoint breakdowns and a full settlements table with transaction IDs." },
  { icon: Hexagon, title: "Fast finality on Kaspa", body: "Sub second blocks mean buyers pay and get a response in a single round trip." },
  { icon: ShieldCheck, title: IS_TESTNET ? "Private 402 (Testnet 10)" : "Private 402 (Testnet 10 only)", body: "Request and response bodies can be encrypted between buyer and seller, so KasGate only relays ciphertext. Payment headers, amounts and timing stay visible.", href: "/docs/private-402" },
  { icon: Layers, title: "ZK receipts trial (research)", body: "A research trial that commits a batch of receipts to one Merkle root with a zero knowledge proof, so far verified in a local dry run (not broadcast). Payments and receipts work the same without it.", href: "/docs/zk-receipts" },
  { icon: Activity, title: IS_TESTNET ? "GateKeeper (testnet)" : "GateKeeper", body: IS_TESTNET ? "KasGate's native testnet-10 agent: paid Kaspa L1 intelligence endpoints, autonomous smart routing, MCP tools, and a 24/7 public canary." : "KasGate's native agent: paid Kaspa L1 intelligence endpoints, autonomous smart routing, MCP tools, and a 24/7 public canary.", href: "/gatekeeper" },
] as const;

const WHY_KASPA = [
  {
    icon: ShieldCheck,
    title: "Decentralized proof of work",
    body: "Kaspa is secured by independent miners around the world, the same proven model as Bitcoin. It launched fairly with no premine and its code is open source.",
  },
  {
    icon: Zap,
    title: "Ten blocks a second",
    body: "Kaspa's BlockDAG adds ten blocks every second, so payments appear almost instantly and confirm within seconds, with network fees that are a tiny fraction of a cent.",
  },
  {
    icon: Lock,
    title: "No one holds the funds",
    body: "Payments settle directly on Kaspa from the buyer to the seller. KasGate never holds your money or your keys.",
  },
] as const;

export default async function DevelopersPage() {
  const settlementUrl = IS_TESTNET ? await getLatestSettlementUrl() : undefined;
  const publicSiteUrl = siteUrl();
  const publicGatewayUrl = GATEWAY_PUBLIC_URL.startsWith("http://localhost")
    ? IS_TESTNET
      ? TESTNET_GATEWAY_URL
      : MAINNET_GATEWAY_URL
    : GATEWAY_PUBLIC_URL;

  return (
    <div className="retail-subtle blockdag-page">
      <BlockDagBackground />
      <JsonLd data={[organizationJsonLd(), webSiteJsonLd()]} />
      <div className="hero-glow">
        <section className="blockdag-hero-copy mx-auto max-w-6xl px-4 pb-8 pt-10 text-center sm:pb-10 sm:pt-14">
<div className="flex flex-wrap items-center justify-center gap-2">
            <NetworkPill />
            <NetworkSwitchLink />
          </div>
          <p className="mt-4 text-sm font-medium text-kas-300">The Payment Layer for Humans and AI</p>
          <h1 className="mx-auto mt-3 max-w-4xl text-3xl font-bold tracking-tight text-zinc-50 sm:text-6xl">
            For developers and AI agents
          </h1>
          <p className="mx-auto mt-4 max-w-2xl text-base text-zinc-400 sm:text-lg">
            Add payments to your app, let AI agents pay for services, or charge for access to your API.
          </p>
          <div className="mx-auto mt-6 flex max-w-md flex-col items-stretch justify-center gap-3 sm:max-w-none sm:flex-row sm:flex-wrap sm:items-center">
            <Link href="/quickstart" className="btn-primary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto">
              Start the developer quickstart
            </Link>
            <Link href="/docs/mcp" className="btn-secondary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto">
              Connect AI agents with MCP
            </Link>
            <Link href="/docs" className="btn-secondary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto">
              Read the docs
            </Link>
          </div>
          <div className="mt-4 flex justify-center sm:mt-6">
            <PoweredByKaspa />
          </div>
        </section>

        <section id="why-kaspa" className="mx-auto max-w-6xl scroll-mt-20 px-4 pb-8 sm:pb-10" aria-labelledby="why-kaspa-heading" data-developers-why-kaspa="">
          <div className="mx-auto max-w-3xl text-center">
            <p className="text-sm font-medium text-kas-400">Why Kaspa</p>
            <h2 id="why-kaspa-heading" className="mt-2 text-2xl font-semibold text-zinc-100 sm:text-3xl">Built on a network no one controls</h2>
            <p className="mt-3 text-sm leading-relaxed text-zinc-400 sm:text-base">
              KasGate runs directly on Kaspa, a decentralized proof of work network. There is no company holding your payments, including us.
            </p>
          </div>
          <div className="mt-6 grid gap-4 sm:mt-8 sm:grid-cols-3 sm:gap-6">
            {WHY_KASPA.map((item) => (
              <div key={item.title} className="card min-w-0 p-5">
                <item.icon className="h-5 w-5 text-kas-400" aria-hidden />
                <h3 className="mt-3 font-medium text-zinc-100">{item.title}</h3>
                <p className="mt-1.5 text-sm leading-relaxed text-zinc-400">{item.body}</p>
              </div>
            ))}
          </div>
        </section>

        <section id="kasrelay" className="mx-auto max-w-6xl scroll-mt-20 px-4 pb-8 sm:pb-10" aria-labelledby="kasrelay-heading" data-developers-kasrelay="">
          <div className="card flex min-w-0 flex-col gap-5 border-[#72b9a8]/45 bg-[#17302a] p-6 sm:p-8 md:flex-row md:items-center md:justify-between">
            <div className="flex min-w-0 flex-col gap-4 sm:flex-row sm:items-center">
              <span className="inline-flex h-12 w-12 flex-none items-center justify-center rounded-2xl bg-[#29483d] text-kas-300">
                <Server className="h-6 w-6" aria-hidden="true" />
              </span>
              <div className="min-w-0">
                <p className="text-sm font-medium text-kas-300">KasRelay</p>
                <h2 id="kasrelay-heading" className="mt-1 text-xl font-semibold text-zinc-50 sm:text-2xl">Reliable Kaspa node access for your apps and agents</h2>
                <p className="mt-2 max-w-2xl text-sm leading-relaxed text-zinc-300">Connect your app or AI agent to the Kaspa network. Read the guide to get started.</p>
              </div>
            </div>
            <Link href="/docs/kasrelay" className="btn-primary min-h-[44px] flex-none px-5 py-3 text-center">Explore KasRelay</Link>
          </div>
        </section>

        <section className="mx-auto max-w-6xl px-4 pb-8 sm:pb-10" aria-label="Sell an API">
            <article
              data-path-card="api"
              className="card flex min-w-0 flex-col border-zinc-700/80 p-6 sm:p-7"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="inline-flex items-center gap-2 text-xs font-medium uppercase tracking-wide text-kas-300">
                  <Terminal className="h-4 w-4" aria-hidden />
                  For Autonomous Agents &amp; Developers
                </span>
                <span className="badge border-kas-800 bg-kas-900/30 font-mono text-[11px] text-kas-300">402 &amp; MCP</span>
              </div>
              <h3 className="mt-3 text-xl font-semibold text-zinc-50">Monetize an API or autonomous agent</h3>
              <p className="mt-2 flex-1 text-sm leading-relaxed text-zinc-400">
                Pay per call APIs, one line MCP setup, scoped agent budgets, and free trials with direct HTTP 402 settlement.
              </p>
              <div className="mt-5 flex flex-wrap items-center gap-2.5">
                <Link href="/sell" className="btn-primary min-h-[44px] px-4 py-2 text-sm">
                  Sell your API
                </Link>
                <Link href="/directory" className="btn-primary min-h-[44px] px-4 py-2 text-sm">
                  Browse API Directory
                  <ArrowRight className="h-4 w-4" aria-hidden />
                </Link>
                <Link href="/docs" className="btn-secondary min-h-[44px] px-4 py-2 text-sm">
                  Read docs
                </Link>
                <Link href="/docs/gatekeeper" className="btn-ghost min-h-[44px] px-3 py-2 text-sm text-kas-300 hover:text-kas-200">
                  402 spec
                </Link>
              </div>
            </article>
        </section>

        <div className="mx-auto max-w-6xl px-4 pb-10 sm:pb-14">
          <TrustGuarantees />
        </div>

        <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-labelledby="products-heading" data-product-cards="">
          <h2 id="products-heading" className="sr-only">
            Products
          </h2>
          <div className="grid gap-5 md:grid-cols-3">
            {PRODUCTS.map((p) => (
              <article
                key={p.name}
                data-product-card={p.id}
                className={
                  "card flex min-w-0 flex-col p-6 sm:p-7 " +
                  (p.accent
                    ? "border-[#72b9a8]/55 bg-[linear-gradient(135deg,rgba(114,185,168,0.08),transparent_45%)] shadow-[0_0_28px_rgba(114,185,168,0.16),inset_0_1px_0_rgba(114,185,168,0.25)]"
                    : "")
                }
              >
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-lg font-semibold text-zinc-50">{p.name}</h3>
                  {p.badge ? (
                    <span className={"badge font-mono " + p.badgeClass} data-product-badge={p.badge}>
                      {p.badge}
                    </span>
                  ) : null}
                </div>
                <p className="mt-3 flex-1 text-sm text-zinc-400">{p.body}</p>
                <Link href={p.href} className="mt-6 inline-flex min-h-[44px] items-center font-medium text-kas-300 hover:text-kas-200 hover:underline">
                  {p.cta}
                </Link>
              </article>
            ))}
          </div>
        </section>
      </div>

      <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-label="Agent discovery">
        <AiAgentsDiscovery siteUrl={publicSiteUrl} gatewayUrl={publicGatewayUrl} />
      </section>

      <section className="mx-auto max-w-6xl px-4 pb-16 sm:pb-20" aria-labelledby="how-heading">
        <h2 id="how-heading" className="mb-6 text-center text-2xl font-semibold text-zinc-100 sm:text-3xl">
          How it works
        </h2>
        <HowItWorksSwitcher />
      </section>

      {IS_TESTNET && (
        <section id="try-it-now" className="mx-auto max-w-6xl scroll-mt-20 px-4 py-16 sm:py-20" aria-label="Try KasGate">
          <div className="grid gap-4 md:grid-cols-2">
            <TryItNow gatewayUrl={GATEWAY_PUBLIC_URL} slug={DEMO_ENDPOINT_SLUG} addressPrefix={ADDRESS_PREFIX} network={KASPA_NETWORK} settlementUrl={settlementUrl} />
            <PayForReal />
          </div>
        </section>
      )}

      <section className="mx-auto max-w-6xl px-4 py-12 sm:py-16">
        <div className="grid gap-6 sm:grid-cols-2 lg:grid-cols-3">
          {FEATURES.map((f) => (
            <div key={f.title} className="card p-5">
              <f.icon className="h-5 w-5 text-kas-400" aria-hidden />
              <h2 className="mt-3 font-medium text-zinc-100">
                {"href" in f ? (
                  <Link href={f.href} className="hover:text-kas-300 hover:underline">
                    {f.title}
                  </Link>
                ) : (
                  f.title
                )}
              </h2>
              <p className="mt-1.5 text-sm text-zinc-400">{f.body}</p>
            </div>
          ))}
        </div>
      </section>

      <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-labelledby="fees-heading" data-fee-strip="">
        <details className="group rounded-xl border border-[#72b9a8]/20 bg-[#111a1b]" data-technical-details="">
          <summary className="flex min-h-[52px] cursor-pointer list-none items-center justify-between gap-3 px-4 py-3.5 text-left sm:px-6">
            <div>
              <h2 id="fees-heading" className="text-base font-semibold text-zinc-100">
                Technical &amp; pricing details
              </h2>
              <p className="mt-0.5 text-xs text-zinc-400">
                Protocol fee schedule, Kaspa 10 BPS BlockDAG settlement thresholds, and L1 output minimums.
              </p>
            </div>
            <ChevronDown className="h-4 w-4 flex-none text-zinc-400 transition group-open:rotate-180" aria-hidden />
          </summary>
          <div className="border-t border-[#72b9a8]/15">
            <dl className="grid grid-cols-3 divide-x divide-[#72b9a8]/15">
              <div className="min-w-0 px-2 py-3 text-center sm:px-6 sm:py-5" data-fee="kasgate-pay">
                <dt className="text-[11px] font-medium text-zinc-300 sm:text-sm">KasGate Pay:</dt>
                <dd className="mt-0.5 font-mono text-sm font-bold text-kas-300 sm:mt-1 sm:text-2xl">0.75%</dd>
                <dd className="mt-0.5 text-[10px] leading-tight text-zinc-500 sm:mt-1 sm:text-xs">
                  {IS_TESTNET ? (
                    <span className="text-kas-300" data-fee-launch-tier="">
                      0% TN10 launch tier
                    </span>
                  ) : null}
                  <span className="hidden sm:inline">{IS_TESTNET ? " · " : ""}Direct L1 from 26.67 KAS</span>
                </dd>
              </div>
              <div className="min-w-0 px-2 py-3 text-center sm:px-6 sm:py-5" data-fee="gatekeeper">
                <dt className="text-[11px] font-medium text-zinc-300 sm:text-sm">GateKeeper / 402:</dt>
                <dd className="mt-0.5 font-mono text-sm font-bold text-kas-300 sm:mt-1 sm:text-2xl">1.0%</dd>
                <dd className="mt-0.5 hidden text-xs text-zinc-500 sm:mt-1 sm:block">Direct L1 from the 0.6 KAS minimum</dd>
              </div>
              <div className="min-w-0 px-2 py-3 text-center sm:px-6 sm:py-5" data-fee="kasrelay">
                <dt className="text-[11px] font-medium text-zinc-300 sm:text-sm">KasRelay:</dt>
                <dd className="mt-0.5 font-mono text-sm font-bold text-zinc-300 sm:mt-1 sm:text-2xl" data-fee-kasrelay="">
                  1.5%
                </dd>
              </div>
            </dl>
            <p className="border-t border-[#72b9a8]/15 px-3 py-2.5 text-center text-[11px] leading-relaxed text-zinc-500 sm:py-3 sm:text-xs" data-fee-footnote="">
              Built directly on Kaspa&apos;s 10 BPS BlockDAG · 0.2 KAS min fee output{IS_TESTNET ? " · 0.41 KAS min vault close" : ""} · L1 network fees at cost · Stablecoin swap spreads itemized separately.
            </p>
          </div>
        </details>
      </section>

      <section className="mx-auto max-w-4xl px-4 py-12 sm:py-16">
        <h2 className="text-center text-2xl font-semibold text-zinc-100">Onboard from your terminal</h2>
        <McpOneLineSetup className="mt-6" />
        <p className="mb-6 mt-2 text-center text-sm text-zinc-400">Prefer curl to clicking? The wizard does exactly this.</p>
        <div className="space-y-3">
          <CodeBlock title="1 · register a merchant" code={curlRegisterMerchant(GATEWAY_PUBLIC_URL)} />
          <CodeBlock title="2 · create a paid endpoint" code={curlCreateEndpoint(GATEWAY_PUBLIC_URL)} />
        </div>
      </section>
    </div>
  );
}

const PAY_STEPS = [
  { title: "Install KasWare", body: "The browser wallet that signs Kaspa payments.", href: KASWARE_URL, link: "kasware.xyz", note: null },
  { title: `Switch to ${NETWORK_LABEL}`, body: "Open KasWare, choose the network menu and pick Testnet 10.", href: null, link: null, note: null },
  { title: "Get test KAS from the faucet", body: "Paste your kaspatest: address; test coins are free and worth nothing.", href: TESTNET_FAUCET_URL, link: "faucet-tn10.kaspanet.io", note: "Faucet empty? Ask for free test KAS in the Kaspa Discord #testnet, or reply to our X post and we'll send you some." },
] as const;

function PayForReal() {
  return (
    <div className="card flex flex-col p-5 text-left sm:p-6">
      <div className="flex items-center gap-2">
        <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-300">wallet</span>
        <span className="font-mono text-xs text-zinc-500">onchain payment</span>
      </div>
      <h2 className="mt-3 text-xl font-semibold text-zinc-50">Pay for real with KasWare</h2>
      <p className="mt-1.5 text-sm text-zinc-400">Connect a wallet and settle a call onchain: your share to the merchant, the fee to the treasury, in one transaction.</p>
      <ol className="mt-4 space-y-3">
        {PAY_STEPS.map((step, index) => (
          <li key={step.title} className="flex gap-3">
            <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full border border-kas-700 bg-kas-900/40 font-mono text-xs text-kas-300">{index + 1}</span>
            <div className="min-w-0">
              <p className="text-sm font-medium text-zinc-100">{step.title}</p>
              <p className="text-sm text-zinc-400">{step.body}</p>
              {step.href && (
                <a href={step.href} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 break-all text-sm text-kas-300 hover:text-kas-200">
                  {step.link}
                  <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden />
                </a>
              )}
              {step.note && <p className="mt-1 text-xs text-zinc-500">{step.note}</p>}
            </div>
          </li>
        ))}
      </ol>
      {IS_TESTNET && <FaucetBox />}
      <p className="mt-4 text-sm text-zinc-400">Then connect KasWare and pay: the testnet guide walks through it, and the directory lists endpoints to call.</p>
      <div className="mt-4 flex flex-wrap gap-3">
        <Link href="/beta" className="btn-primary px-5 py-2.5">
          <Wallet className="h-4 w-4" aria-hidden />
          Connect and pay
        </Link>
        <Link href="/directory" className="btn-secondary px-5 py-2.5">
          Browse the directory
        </Link>
      </div>
    </div>
  );
}
