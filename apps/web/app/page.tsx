import { Server, ArrowRight, BadgePercent, CalendarCheck, Globe, HandCoins, Link2, QrCode, Send, ShoppingBag, UserPlus, Wallet, Zap } from "lucide-react";
import Link from "next/link";
import { JsonLd } from "@/components/json-ld";
import { HomeBlockDagBackground } from "@/components/home-blockdag-background";
import { PayoutHelpLinks } from "@/components/payout-help-links";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { RetailProductVisual } from "@/components/retail-product-visual";
import { homeMetadata, organizationJsonLd, webSiteJsonLd } from "@/lib/seo";
import { readSessionToken } from "@/lib/server/session";
import { merchantCtaHref } from "@/lib/store-onboarding";

export const dynamic = "force-dynamic";

export const metadata = homeMetadata();

const WAYS = [
  { icon: Link2, title: "Send a payment link", body: "Set a price in your local currency and send the link to your customer by message or email.", href: "/docs/pay", cta: "Learn about payment links" },
  { icon: QrCode, title: "Get paid at your counter", body: "Show a QR code at your shop, café or market stall and get paid in seconds.", href: "/docs/pay", cta: "See how in store payments work" },
  { icon: ShoppingBag, title: "Add payments to your online shop", body: "Connect Shopify or WooCommerce, or add KasGate to your own website.", href: "/business#ways", cta: "Connect your online shop" },
];

export default async function LandingPage() {
  const merchantHref = merchantCtaHref((await readSessionToken()) !== null, "/dashboard#dash-pay");

  return (
    <div className="retail-page home-blockdag-page">
      <HomeBlockDagBackground />
      <JsonLd data={[organizationJsonLd(), webSiteJsonLd()]} />
      <div className="hero-glow">
        <section className="retail-hero mx-auto max-w-6xl px-4 pb-10 pt-8 text-center sm:pb-16 sm:pt-14" data-home-hero="">
          <div className="retail-hero-copy">
          <p className="text-sm font-medium text-kas-300">The Payment Layer for Humans and AI</p>
          <p className="mt-1.5 text-sm font-medium text-zinc-300" data-customers-pay-kaspa="">Customers pay with Kaspa</p>
          <h1 className="mx-auto mt-3 max-w-4xl text-4xl font-bold tracking-tight text-zinc-50 sm:mt-6 sm:text-6xl">
            Get paid online and in your store
          </h1>
          <p className="mx-auto mt-4 max-w-2xl text-base text-zinc-400 sm:mt-6 sm:text-lg" data-hero-subhead="">
            Set your prices in your local currency and share a payment link, add payments to your online shop, or show a QR code at your counter. Low fees, fast payments, and no monthly fees.
          </p>
          <div className="mx-auto mt-6 flex max-w-md flex-col items-stretch justify-center gap-2.5 sm:mt-9 sm:max-w-none sm:flex-row sm:items-center sm:gap-3">
            <Link href="/onboarding?path=store" className="btn-primary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto" data-hero-cta="store">
              Start selling
            </Link>
            <a href="#how-it-works" className="btn-secondary min-h-[44px] w-full px-6 py-3 text-base sm:w-auto">
              See how it works
            </a>
          </div>
          <p className="mx-auto mt-4 max-w-md text-sm font-medium text-zinc-300" data-hero-reassurance="">
            Sign up with your email · Your money goes directly to you
          </p>
          <p className="mx-auto mt-1.5 max-w-md text-xs text-zinc-400" data-payout-after-signup="">
            You can add how you get paid after signup.
          </p>
          <PayoutHelpLinks className="mt-3 justify-center lg:justify-start" />
          <div className="mt-5 flex justify-center sm:mt-8" data-hero-powered-by="">
            <PoweredByKaspa />
          </div>
          </div>
          <RetailProductVisual />
        </section>
      </div>

      <div className="mx-auto max-w-6xl px-4 pb-8" data-trust-strip="">
        <ul className="retail-trust" aria-label="Why choose KasGate">
          {[
            { icon: BadgePercent, label: "Low fees" },
            { icon: HandCoins, label: "Money goes straight to you" },
            { icon: CalendarCheck, label: "No monthly fees" },
            { icon: Zap, label: "Fast settlement" },
          ].map((item) => (
            <li key={item.label}><item.icon aria-hidden="true" /><span>{item.label}</span></li>
          ))}
        </ul>
      </div>

      <section id="how-it-works" className="mx-auto max-w-6xl scroll-mt-20 px-4 pb-12 sm:pb-16" aria-labelledby="how-heading">
        <h2 id="how-heading" className="mb-6 text-center text-2xl font-semibold text-zinc-100 sm:text-3xl">
          Make your first sale in three steps
        </h2>
        <ol className="grid gap-5 md:grid-cols-3">
          {[
            ["Create your account", "Sign up with your email. You do not need to know anything about crypto to begin."],
            ["Choose how to receive your money", "Follow the setup guide to connect the place where you want to receive your money."],
            ["Share your payment link or connect your store", "Enter your price in your local currency, send the link or show a QR code, and get paid quickly."],
          ].map(([title, body], i) => (
            <li key={title} className="card min-w-0 p-6">
              <div className="flex items-center justify-between gap-3">
                <span className="retail-icon">
                  {i === 0 ? <UserPlus aria-hidden="true" /> : i === 1 ? <Wallet aria-hidden="true" /> : <Send aria-hidden="true" />}
                </span>
                <span className="retail-step text-sm font-semibold">{i + 1}</span>
              </div>
              <h3 className="mt-4 text-lg font-semibold text-zinc-50">{title}</h3>
              <p className="mt-2 text-sm leading-relaxed text-zinc-400">{body}</p>
            </li>
          ))}
        </ol>
      </section>

      <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-labelledby="ways-heading">
        <h2 id="ways-heading" className="mb-6 text-center text-2xl font-semibold text-zinc-100 sm:text-3xl">
          Get paid wherever you sell
        </h2>
        <div className="grid gap-5 md:grid-cols-3">
          {WAYS.map((w) => (
            <article key={w.title} className="card flex min-w-0 flex-col p-6">
              <span className="retail-icon"><w.icon aria-hidden="true" /></span>
              <h3 className="mt-3 text-lg font-semibold text-zinc-50">{w.title}</h3>
              <p className="mt-2 flex-1 text-sm leading-relaxed text-zinc-400">{w.body}</p>
              <Link href={w.href} className="mt-5 inline-flex min-h-[44px] items-center font-medium text-kas-300 hover:text-kas-200 hover:underline">
                {w.cta}
              </Link>
            </article>
          ))}
        </div>
      </section>

      <section className="mx-auto max-w-6xl px-4 pb-12 sm:pb-16" aria-label="Why KasGate">
        <div className="card grid gap-6 p-6 sm:p-8 md:grid-cols-3">
          <div className="min-w-0">
            <Globe className="h-5 w-5 text-kas-400" aria-hidden />
            <h2 className="mt-3 text-lg font-semibold text-zinc-50">Prices in your local currency</h2>
            <p className="mt-2 text-sm leading-relaxed text-zinc-400">You and your customers see the familiar price first, so everyone knows what a purchase costs.</p>
          </div>
          <div className="min-w-0">
            <Zap className="h-5 w-5 text-kas-400" aria-hidden />
            <h2 className="mt-3 text-lg font-semibold text-zinc-50">Fast payments, directly to you</h2>
            <p className="mt-2 text-sm leading-relaxed text-zinc-400">Customers pay with Kaspa behind a simple checkout. Your money goes straight to you, and KasGate never holds it.</p>
          </div>
          <div className="min-w-0">
            <ShoppingBag className="h-5 w-5 text-kas-400" aria-hidden />
            <h2 className="mt-3 text-lg font-semibold text-zinc-50">Low fees, no monthly subscription</h2>
            <p className="mt-2 text-sm leading-relaxed text-zinc-400">
              Pay only when you get paid.{" "}
              <Link href="/legal/fees" className="text-kas-300 underline">See the full fee details</Link>.
            </p>
          </div>
        </div>
      </section>

      <section className="mx-auto max-w-6xl px-4 pb-16 sm:pb-20" aria-labelledby="choose-path-heading" data-choose-path="">
        <h2 id="choose-path-heading" className="mb-6 text-center text-2xl font-semibold text-zinc-100 sm:text-3xl">
          One place for people and apps
        </h2>
        <div className="grid gap-5 md:grid-cols-2">
          <article data-path-card="store" className="card flex min-w-0 flex-col border-[#72b9a8]/45 bg-[linear-gradient(135deg,rgba(114,185,168,0.08),transparent_55%)] p-5 sm:p-7">
            <h3 className="text-xl font-semibold text-zinc-50">For businesses</h3>
            <p className="mt-2 flex-1 text-sm leading-relaxed text-zinc-400">Everything you need to start taking payments for your shop, online store or market stall, with help getting set up.</p>
            <div className="mt-5 flex flex-wrap items-center gap-2.5">
              <Link href="/business" className="btn-primary min-h-[44px] px-4 py-2 text-sm">
                Explore KasGate for business
                <ArrowRight className="h-4 w-4" aria-hidden />
              </Link>
              <Link href={merchantHref} className="btn-secondary min-h-[44px] px-4 py-2 text-sm">
                Open my store
              </Link>
            </div>
          </article>
          <article data-path-card="api" className="card flex min-w-0 flex-col border-zinc-700/80 p-5 sm:p-7">
            <h3 className="text-xl font-semibold text-zinc-50">For developers and AI agents</h3>
            <p className="mt-2 flex-1 text-sm leading-relaxed text-zinc-400">Integrate payments into your app, connect an AI agent, or earn money by selling access to your API.</p>
            <Link href="/docs/kasrelay" className="mt-4 flex min-w-0 items-center gap-3 rounded-xl border border-[#cfe0d2] bg-white p-4 hover:border-[#72b9a8]" data-home-kasrelay="">
              <span className="retail-icon"><Server aria-hidden="true" /></span>
              <span className="min-w-0 flex-1">
                <span className="block font-semibold text-zinc-50">KasRelay</span>
                <span className="mt-1 block text-sm text-zinc-400">Reliable Kaspa node access for your apps and agents</span>
              </span>
              <ArrowRight className="h-4 w-4 flex-none" aria-hidden="true" />
            </Link>
            <div className="mt-5 flex flex-wrap items-center gap-2.5">
              <Link href="/developers" className="btn-secondary min-h-[44px] px-4 py-2 text-sm">
                Explore developer tools
                <ArrowRight className="h-4 w-4" aria-hidden />
              </Link>
              <Link href="/sell" className="btn-primary min-h-[44px] px-4 py-2 text-sm">
                Sell your API
              </Link>
            </div>
          </article>
        </div>
      </section>
    </div>
  );
}
