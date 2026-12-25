import { Activity, ArrowRight, Bot, ChevronDown, ExternalLink, FileSpreadsheet, Gauge, Hexagon, Layers, Lock, ShieldCheck, Store, Terminal, Wallet, Zap } from "lucide-react";
import Link from "next/link";
import { AiAgentsDiscovery } from "@/components/ai-agents-discovery";
import { CheckoutPreviewTrigger } from "@/components/checkout-preview-modal";
import { CodeBlock } from "@/components/code-block";
import { FaucetBox } from "@/components/faucet-box";
import { HowItWorksSwitcher } from "@/components/how-it-works-switcher";
import { JsonLd } from "@/components/json-ld";
import { KasGateMark } from "@/components/kasgate-mark";
import { KaspaLogo } from "@/components/kaspa-logo";
import { McpOneLineSetup } from "@/components/mcp-one-line-setup";
import { PaySuiteHighlights, ShopifyLogo, WooCommerceLogo } from "@/components/pay-surfaces";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { NetworkPill } from "@/components/site-chrome";
import { TrustGuarantees } from "@/components/trust-guarantees";
import { TryItNow } from "@/components/try-it-now";
import { ADDRESS_PREFIX, DEMO_ENDPOINT_SLUG, GATEWAY_PUBLIC_URL, IS_TESTNET, KASPA_NETWORK, KASWARE_URL, NETWORK_LABEL, TESTNET_FAUCET_URL } from "@/lib/config";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, homeMetadata, organizationJsonLd, siteUrl, webSiteJsonLd } from "@/lib/seo";
import { getLatestSettlementUrl } from "@/lib/server/gateway";
import { readSessionToken } from "@/lib/server/session";
import { merchantCtaHref } from "@/lib/store-onboarding";
import { curlCreateEndpoint, curlRegisterMerchant } from "@/lib/snippets";

export const dynamic = "force-dynamic";

export const metadata = homeMetadata();

const PRODUCTS = [
  {
    id: "gatekeeper",
    name: "GateKeeper / 402",
    badge: "LIVE",
    badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]",
    accent: true,
    body: "Pay-per-call metering and vault-batched HTTP 402 micro-payments for APIs and AI agents.",
    href: "/gatekeeper",
    cta: "Explore GateKeeper →",
  },
  {
    id: "kasgate-pay",
    name: "KasGate Pay",
    badge: "LIVE",
    badgeClass: "border-[#6bb5a3] bg-[#6bb5a3] text-[#0a1412]",
    accent: false,
    body: "Instant merchant checkout in KAS, USDC, and USDT across Pay Links, In-Person POS, WooCommerce, and Shopify, with direct wallet settlement.",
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
  { icon: Zap, title: "60-second, zero-code onboarding", body: "Paste your upstream API URL, set a price in KAS, get a live proxy URL. Your API stays untouched." },
  { icon: Lock, title: "Non-custodial by design", body: "Each paid call is one Kaspa transaction: your share straight to your address, the 1.0% platform fee to the treasury. We never hold your funds." },
  { icon: Bot, title: "Built for AI agents", body: "x402-style HTTP 402 handshake plus a public directory and machine-readable manifest that agents can crawl." },
  { icon: FileSpreadsheet, title: "Tax-ready ledger", body: "Every settlement records KAS and the USD value at settlement. Export a CSV for your accountant in one click." },
  { icon: Gauge, title: "Live analytics", body: "Daily revenue, per-endpoint breakdowns and a full settlements table with transaction IDs." },
  { icon: Hexagon, title: "Fast finality on Kaspa", body: "Sub-second blocks mean buyers pay and get a response in a single round trip." },
  { icon: ShieldCheck, title: IS_TESTNET ? "Private 402 (Testnet 10)" : "Private 402 (Testnet 10 only)", body: "Request and response bodies can be encrypted between buyer and seller, so KasGate only relays ciphertext. Payment headers, amounts and timing stay visible.", href: "/docs/private-402" },
  { icon: Layers, title: "ZK receipts trial (research)", body: "A research trial that commits a batch of receipts to one Merkle root with a zero-knowledge proof, so far verified in a local dry run (not broadcast). Payments and receipts work the same without it.", href: "/docs/zk-receipts" },
  { icon: Activity, title: IS_TESTNET ? "GateKeeper (testnet)" : "GateKeeper", body: IS_TESTNET ? "KasGate's native testnet-10 AI agent: paid Kaspa L1 intelligence endpoints, autonomous smart routing, MCP tools, and a 24/7 public canary." : "KasGate's native AI agent: paid Kaspa L1 intelligence endpoints, autonomous smart routing, MCP tools, and a 24/7 public canary.", href: "/gatekeeper" },
] as const;

export default async function LandingPage() {
  const settlementUrl = IS_TESTNET ? await getLatestSettlementUrl() : undefined;
  const merchantHref = merchantCtaHref((await readSessionToken()) !== null, "/dashboard#dash-pay");
  const publicSiteUrl = siteUrl();
  const publicGatewayUrl = GATEWAY_PUBLIC_URL.startsWith("http://localhost")
    ? IS_TESTNET
      ? TESTNET_GATEWAY_URL
      : MAINNET_GATEWAY_URL
    : GATEWAY_PUBLIC_URL;

  return (
    <div>
      <JsonLd data={[organizationJsonLd(), webSiteJsonLd()]} />
      <div className="hero-glow">
        <section className="mx-auto max-w-6xl px-4 pb-5 pt-5 text-center sm:pb-10 sm:pt-14" data-home-hero="">
          <NetworkPill />
          <h1 className="mx-auto mt-3 max-w-4xl text-3xl font-bold tracking-tight text-zinc-50 sm:mt-6 sm:text-6xl">
            <span className="hidden sm:block">Non-Custodial Payments &amp; Pay-Per-Call APIs for Kaspa</span>
            <span className="sm:hidden">Non Custodial Payments &amp; Pay Per Call APIs for Kaspa</span>
          </h1>
          <p className="mx-auto mt-3 max-w-2xl text-sm text-zinc-400 sm:mt-6 sm:text-lg" data-hero-subhead="">
            Accept KAS, USDC, and USDT in your store with zero monthly fees, or monetize any API with instant HTTP 402 payments on Kaspa.
          </p>
          <div className="mx-auto mt-5 flex max-w-md flex-col items-stretch justify-center gap-2.5 sm:mt-9 sm:max-w-none sm:flex-row sm:items-center sm:gap-3">
            <Link href="/onboarding?path=store" className="btn-primary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto" data-hero-cta="store">
              Accept KAS, USDC &amp; USDT
            </Link>
            <Link href="/onboarding" className="btn-secondary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto" data-hero-cta="monetize">
              Monetize an API
            </Link>
          </div>
          <p className="mx-auto mt-3 max-w-md text-xs font-medium text-zinc-300 sm:text-sm" data-hero-reassurance="">
            Non custodial · No monthly fees · No crypto wallet needed
          </p>
          <div className="mt-4 flex justify-center sm:mt-8" data-hero-powered-by="">
            <PoweredByKaspa />
          </div>
        </section>

        <section className="mx-auto max-w-6xl px-4 pb-8 sm:pb-10" aria-labelledby="choose-path-heading" data-choose-path="">
          <div className="mb-2.5 text-center sm:mb-4">
            <h2 id="choose-path-heading" className="text-sm font-medium uppercase tracking-wider text-kas-300">
              Choose your path
            </h2>
          </div>
          <div className="grid gap-5 md:grid-cols-2">
            <article
              data-path-card="store"
              className="card flex min-w-0 flex-col border-[#72b9a8]/45 bg-[linear-gradient(135deg,rgba(114,185,168,0.08),transparent_55%)] p-5 sm:p-7"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="inline-flex items-center gap-2 text-xs font-medium uppercase tracking-wide text-kas-300">
                  <Store className="h-4 w-4" aria-hidden />
                  For Merchants / KasGate Pay
                </span>
                <div className="flex items-center gap-2">
                  <KasGateMark className="h-5 w-auto" />
                  <KaspaLogo className="h-5 w-5" />
                  <WooCommerceLogo className="h-4 w-auto" />
                  <ShopifyLogo className="h-4 w-4" />
                </div>
              </div>
              <h3 className="mt-3 text-xl font-semibold text-zinc-50">Accept payments for my store</h3>
              <p className="mt-2 flex-1 text-sm leading-relaxed text-zinc-400">
                Accept KAS, USDC, and USDT checkout links, in person POS, Shopify, and WooCommerce with zero middleman custody.
              </p>
              <div className="mt-5 flex flex-wrap items-center gap-2.5">
                <Link href="/pay" className="btn-primary min-h-[44px] px-4 py-2 text-sm">
                  Explore KasGate Pay
                  <ArrowRight className="h-4 w-4" aria-hidden />
                </Link>
                <CheckoutPreviewTrigger />
                <Link href={merchantHref} className="btn-ghost min-h-[44px] px-3 py-2 text-sm text-kas-300 hover:text-kas-200" data-store-dashboard-cta="">
                  Store Dashboard
                </Link>
              </div>
            </article>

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
          </div>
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

      <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-label="KasGate Pay features" data-home-pay-suite="">
        <div className="card min-w-0 p-5 sm:p-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h2 className="text-lg font-semibold text-zinc-50">
              <span className="text-kas-400">KasGate Pay</span> for online stores, invoices, and in-person sales
            </h2>
            <Link href="/pay" className="inline-flex min-h-[44px] items-center font-medium text-kas-300 hover:text-kas-200 hover:underline">
              Explore KasGate Pay
            </Link>
          </div>
          <PaySuiteHighlights className="mt-4" heading="What you get" merchantHref={merchantHref} />
        </div>
      </section>

      <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-label="AI agent discovery">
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
                <dd className="mt-0.5 hidden text-xs text-zinc-500 sm:mt-1 sm:block">Direct L1 from 20 KAS</dd>
              </div>
              <div className="min-w-0 px-2 py-3 text-center sm:px-6 sm:py-5" data-fee="kasrelay">
                <dt className="text-[11px] font-medium text-zinc-300 sm:text-sm">KasRelay:</dt>
                <dd className="mt-0.5 font-mono text-sm font-bold text-zinc-300 sm:mt-1 sm:text-2xl" data-fee-kasrelay="">
                  1.5%
                </dd>
              </div>
            </dl>
            <p className="border-t border-[#72b9a8]/15 px-3 py-2.5 text-center text-[11px] leading-relaxed text-zinc-500 sm:py-3 sm:text-xs" data-fee-footnote="">
              Built directly on Kaspa&apos;s 10 BPS BlockDAG · 0.2 KAS min fee output · 0.41 KAS min vault close · L1 network fees at cost · Stablecoin swap spreads itemized separately.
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
        <span className="font-mono text-xs text-zinc-500">on-chain payment</span>
      </div>
      <h2 className="mt-3 text-xl font-semibold text-zinc-50">Pay for real with KasWare</h2>
      <p className="mt-1.5 text-sm text-zinc-400">Connect a wallet and settle a call on-chain: your share to the merchant, the fee to the treasury, in one transaction.</p>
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
      <p className="mt-4 text-sm text-zinc-400">Then connect KasWare and pay: the beta guide walks through it, and the directory lists endpoints to call.</p>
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
