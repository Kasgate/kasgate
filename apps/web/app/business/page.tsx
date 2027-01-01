import { Link2, QrCode, Send, ShoppingBag, Store, UserPlus, Wallet } from "lucide-react";
import Link from "next/link";
import { BlockDagBackground } from "@/components/blockdag-background";
import { PayoutHelpLinks } from "@/components/payout-help-links";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { pageMetadata } from "@/lib/seo";

export const metadata = pageMetadata({
  title: "For businesses",
  description: "Get paid online and in your store with low fees and fast payments. Set prices in your local currency and start selling in three steps. The Payment Layer for Humans and AI. Powered by Kaspa.",
  path: "/business",
});

const WAYS = [
  { icon: Link2, title: "Payment links", body: "Create a link with your price in your local currency and share it wherever you talk to customers." },
  { icon: QrCode, title: "QR codes at your counter", body: "Show a QR code in your shop, café or market stall. Your customer scans it, sees the price in your local currency, and pays in seconds." },
  { icon: ShoppingBag, title: "Shopify", body: "Add KasGate payments to your Shopify store so customers can check out with you.", href: "/docs/shopify", cta: "Set up Shopify" },
  { icon: Store, title: "WooCommerce", body: "Install the KasGate plugin for WooCommerce to get paid through your existing online shop.", href: "/docs/woocommerce", cta: "Set up WooCommerce" },
];

export default function BusinessPage() {
  return (
    <div className="retail-page blockdag-page"><BlockDagBackground /><div className="mx-auto min-w-0 max-w-6xl px-4 py-10 sm:py-14">
      <section className="retail-intro blockdag-hero-copy mx-auto max-w-3xl rounded-3xl px-2 py-6 text-center sm:px-8 sm:py-10">
        <p className="text-sm font-medium text-kas-300">For businesses · Customers pay with Kaspa</p>
        <h1 className="mt-3 text-3xl font-bold tracking-tight text-zinc-50 sm:text-5xl">Simple payments for your business</h1>
        <p className="mt-4 text-base leading-relaxed text-zinc-400 sm:text-lg">
          Set your prices in your local currency and get paid quickly, online or in person. No monthly fees, and your money goes directly to you.
        </p>
        <div className="mx-auto mt-6 flex max-w-md flex-col justify-center gap-3 sm:max-w-none sm:flex-row">
          <Link href="/onboarding?path=store" className="btn-primary min-h-[44px] px-6 py-3 text-base">Sign up and start selling</Link>
          <Link href="/dashboard" className="btn-secondary min-h-[44px] px-6 py-3 text-base">Go to your dashboard</Link>
        </div>
        <p className="mt-3 text-xs text-zinc-400" data-payout-after-signup="">You can add how you get paid after signup.</p>
        <PayoutHelpLinks className="mt-3 justify-center" />
      </section>

      <section id="ways" className="mt-12 scroll-mt-20 sm:mt-16" aria-labelledby="business-ways">
        <h2 id="business-ways" className="mb-6 text-2xl font-semibold text-zinc-100">Ways to get paid</h2>
        <div className="grid gap-5 sm:grid-cols-2">
          {WAYS.map((w) => (
            <article key={w.title} className="card flex min-w-0 flex-col p-6">
              <div className="mb-4"><span className="retail-icon"><w.icon aria-hidden="true" /></span></div>
              <h3 className="text-lg font-semibold text-zinc-50">{w.title}</h3>
              <p className="mt-2 flex-1 text-sm leading-relaxed text-zinc-400">{w.body}</p>
              {w.href ? (
                <Link href={w.href} className="mt-4 inline-flex min-h-[44px] items-center font-medium text-kas-300 hover:text-kas-200 hover:underline">{w.cta}</Link>
              ) : null}
            </article>
          ))}
        </div>
      </section>

      <section className="mt-12 sm:mt-16" aria-labelledby="business-start">
        <h2 id="business-start" className="mb-6 text-2xl font-semibold text-zinc-100">Getting started is easy</h2>
        <ol className="grid gap-5 md:grid-cols-3">
          <li className="card min-w-0 p-6">
            <div className="mb-4"><span className="retail-icon"><UserPlus aria-hidden="true" /></span></div>
            <h3 className="text-lg font-semibold text-zinc-50">1. Sign up with email</h3>
            <p className="mt-2 text-sm leading-relaxed text-zinc-400">Create your account and tell us about your business.</p>
          </li>
          <li className="card min-w-0 p-6">
            <div className="mb-4"><span className="retail-icon"><Wallet aria-hidden="true" /></span></div>
            <h3 className="text-lg font-semibold text-zinc-50">2. Choose where your money goes</h3>
            <p className="mt-2 text-sm leading-relaxed text-zinc-400">Follow the setup guide. Customers pay with Kaspa, and your money goes directly to you.</p>
          </li>
          <li className="card min-w-0 p-6">
            <div className="mb-4"><span className="retail-icon"><Send aria-hidden="true" /></span></div>
            <h3 className="text-lg font-semibold text-zinc-50">3. Start getting paid</h3>
            <p className="mt-2 text-sm leading-relaxed text-zinc-400">Share a payment link or connect your store, then track your sales in your dashboard.</p>
          </li>
        </ol>
        <p className="mt-6 text-sm leading-relaxed text-zinc-400">
          There are no monthly fees. You pay a low fee when you get paid, plus any network costs.{" "}
          <Link href="/legal/fees" className="text-kas-300 underline">Read the fee details</Link>{" "}
          or{" "}
          <Link href="/docs/pay" className="text-kas-300 underline">follow the store guide</Link>.
        </p>
      </section>

      <section className="card mt-12 p-6 text-center sm:mt-16 sm:p-8">
        <h2 className="text-2xl font-semibold text-zinc-100">Ready to start selling?</h2>
        <p className="mt-3 text-sm text-zinc-400">
          Need help? <Link href="/contact" className="text-kas-300 underline">Contact us</Link> and we will help you set up your store.
        </p>
        <div className="mt-6 flex flex-col justify-center gap-3 sm:flex-row">
          <Link href="/onboarding?path=store" className="btn-primary min-h-[44px] px-6 py-3">Create your account</Link>
          <Link href="/dashboard" className="btn-secondary min-h-[44px] px-6 py-3">Go to your dashboard</Link>
        </div>
        <p className="mt-8 text-sm font-medium text-kas-300">The Payment Layer for Humans and AI</p>
        <div className="mt-3 flex justify-center"><PoweredByKaspa /></div>
      </section>
    </div></div>
  );
}
