import type { Metadata } from "next";
import { Github, Mail, Twitter } from "lucide-react";
import { EmailOff } from "@/components/email-off";
import { JsonLd } from "@/components/json-ld";
import { ABOUT_SEO, aboutPageJsonLd, founderPersonJsonLd, pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: ABOUT_SEO.title,
  description: ABOUT_SEO.description,
  path: "/about",
});

const CONNECT_LINKS = [
  { icon: Twitter, label: "X @KasGateHQ", href: "https://x.com/KasGateHQ", external: true },
  { icon: Twitter, label: "X @KyleKasGate", href: "https://x.com/KyleKasGate", external: true },
  { icon: Github, label: "GitHub", href: "https://github.com/Kasgate/kasgate", external: true },
  { icon: Mail, label: "Support", href: "mailto:support@kasgate.app", external: false },
] as const;

export default function AboutPage() {
  return (
    <div className="mx-auto max-w-6xl px-4 py-12">
      <JsonLd data={[aboutPageJsonLd(), founderPersonJsonLd()]} />

      <div className="grid items-start gap-10 lg:grid-cols-[minmax(0,1fr)_340px] lg:gap-14">
        <div className="min-w-0">
          <p className="text-xs font-medium uppercase tracking-wide text-kas-400">About</p>
          <h1 className="mt-2 text-3xl font-bold tracking-tight text-zinc-50 sm:text-4xl lg:text-5xl">The Payment Layer for Humans and AI</h1>
          <p className="mt-5 max-w-2xl text-base leading-relaxed text-zinc-300 sm:text-lg">
            KasGate is non custodial payment infrastructure built on Kaspa so online stores, local merchants, APIs, and autonomous AI agents can accept instant payments without giving up custody of their funds.
          </p>

          <section className="mt-12" aria-labelledby="why-we-built-kasgate">
            <h2 id="why-we-built-kasgate" className="text-xl font-semibold tracking-tight text-zinc-50 sm:text-2xl">
              Why We Built KasGate
            </h2>
            <div className="mt-4 max-w-2xl space-y-4 leading-relaxed text-zinc-400">
              <p>
                Traditional payment rails charge steep fees, hold payouts, and expose merchants to chargebacks, while most crypto payment tools still ask store owners to trust a custodial middleman. KasGate was built to fix both. Direct KAS payments go straight from buyer to merchant wallet on Kaspa mainnet in seconds, and merchants who prefer USD stability can auto settle into USDC or USDT without KasGate ever holding their funds.
              </p>
              <p>
                On the developer side, GateKeeper brings native HTTP 402 pay per call monetization and MCP tooling to Kaspa, letting APIs and AI agents pay for resources programmatically with zero subscriptions or accounts.
              </p>
            </div>
          </section>
        </div>

        <figure className="order-first mx-auto w-full max-w-[260px] sm:max-w-[300px] lg:order-last lg:mt-8 lg:max-w-[340px]">
          <div className="relative overflow-hidden rounded-2xl border border-[#72b9a8]/20 bg-[#0b1112] shadow-[0_24px_60px_-24px_rgba(0,0,0,0.8)] ring-1 ring-white/[0.04]">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src="/kyle-fry-founder.jpg"
              alt="Kyle Fry, Founder of KasGate"
              width={1366}
              height={2049}
              decoding="async"
              className="block h-auto w-full object-cover"
            />
            <div
              aria-hidden
              className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_center,transparent_55%,rgba(9,14,15,0.55)_100%)] shadow-[inset_0_0_0_1px_rgba(114,185,168,0.08)]"
            />
            <div aria-hidden className="pointer-events-none absolute inset-x-0 bottom-0 h-24 bg-gradient-to-t from-[#0b1112]/80 to-transparent" />
          </div>
          <figcaption className="mt-3 text-center text-sm text-zinc-500">
            <span className="font-medium text-zinc-200">Kyle Fry</span>, Founder of KasGate
          </figcaption>
        </figure>
      </div>

      <section className="card mt-12 p-6 sm:p-8" aria-labelledby="about-the-founder">
        <h2 id="about-the-founder" className="text-xl font-semibold tracking-tight text-zinc-50 sm:text-2xl">
          About the Founder
        </h2>
        <p className="mt-4 text-zinc-200">
          <span className="font-semibold text-zinc-50">Kyle Fry</span>, Founder of KasGate
        </p>
        <p className="mt-3 max-w-3xl leading-relaxed text-zinc-400">
          Kyle has spent over a decade in crypto and has been an active Kaspa miner, builder, and community member since 2023. Before building KasGate, his background spanned retail and hospitality operations, customer relations, and education, giving him firsthand experience with what everyday merchants actually need at checkout: fast settlement, simple setup, and zero friction.
        </p>
      </section>

      <section className="mt-12" aria-labelledby="connect">
        <h2 id="connect" className="text-xl font-semibold tracking-tight text-zinc-50 sm:text-2xl">
          Connect
        </h2>
        <ul className="mt-4 flex flex-wrap gap-3">
          {CONNECT_LINKS.map(({ icon: Icon, label, href, external }) => (
            <li key={href}>
              {href.startsWith("mailto:") ? (
                // The mailto href is guarded so edge email obfuscation cannot rewrite it before hydration.
                <EmailOff>
                  <a href={href} className="btn-secondary min-h-[44px]">
                    <Icon className="h-4 w-4 text-kas-400" aria-hidden />
                    {label}
                  </a>
                </EmailOff>
              ) : (
                <a
                  href={href}
                  className="btn-secondary min-h-[44px]"
                  {...(external ? { target: "_blank", rel: "noopener noreferrer" } : {})}
                >
                  <Icon className="h-4 w-4 text-kas-400" aria-hidden />
                  {label}
                </a>
              )}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
