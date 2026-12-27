import type { Metadata } from "next";
import { ArrowRight, CheckCircle2, Code2, Link2 } from "lucide-react";
import Link from "next/link";
import { GuidedStoreSetupCta } from "@/components/guided-store-setup-cta";
import { GuidedStoreSetupDocsNote } from "@/components/guided-store-setup-docs-note";
import { C, GuideBrand, GuideBreadcrumb, GuideList, GuideSourceLink, GuideStep } from "@/components/merchant-guide";
import { SHOPIFY_PLUGIN_URL, ShopifyLogo } from "@/components/pay-surfaces";
import { IS_TESTNET } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";
import { readSessionToken } from "@/lib/server/session";
import { merchantCtaHref } from "@/lib/store-onboarding";

export const metadata: Metadata = pageMetadata({
  title: "KasGate Pay for Shopify: setup guide",
  description: "Start accepting KAS, USDC, and USDT on Shopify in two minutes with embeddable KasGate Pay buttons and hosted Checkout Links, or connect the custom Shopify Payments Partner bridge.",
  path: "/docs/shopify",
});

export default async function ShopifyGuidePage() {
  const merchantHref = merchantCtaHref((await readSessionToken()) !== null, "/dashboard#dash-pay");
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <GuideBreadcrumb label="Shopify" />
      <div className="mt-4">
        <GuideBrand logo={<ShopifyLogo className="h-8 w-7" />} />
      </div>
      <h1 className="mt-5 text-3xl font-bold tracking-tight text-zinc-50">Set up KasGate Pay for Shopify</h1>
      <p className="mt-4 text-zinc-400">
        Start accepting KAS, USDC, and USDT on your Shopify store in two minutes with direct wallet settlement. Non technical store owners can paste a ready made Pay button or Checkout Link right away, with zero coding or partner approval required.
        {IS_TESTNET ? " This site runs on Kaspa Testnet 10, where test KAS has no value." : ""}
      </p>

      <GuidedStoreSetupCta platform="shopify" className="mt-6" />

      <GuidedStoreSetupDocsNote platform="shopify" className="mt-6" />

      <section
        id="quick-start"
        aria-labelledby="shopify-quick-start-heading"
        data-testid="shopify-quick-start"
        className="card mt-6 border-[#72b9a8]/45 bg-[linear-gradient(135deg,rgba(114,185,168,0.10),transparent_60%)] p-5 sm:p-6"
      >
        <div className="flex flex-wrap items-center gap-2">
          <span className="badge border-kas-700/60 bg-kas-900/40 text-xs text-kas-300">Works right now</span>
          <span className="text-xs text-zinc-400">Two minute setup, no coding or partner approval</span>
        </div>
        <h2 id="shopify-quick-start-heading" className="mt-3 text-xl font-semibold text-zinc-50">
          Fastest way for Shopify store owners
        </h2>
        <p className="mt-2 text-sm text-zinc-300">
          Sign in to your KasGate dashboard with email, save your KAS, USDC, or USDT payout address, and pick either option below.
        </p>

        <div className="mt-4 grid gap-4 sm:grid-cols-2">
          <div className="rounded-xl border border-zinc-800 bg-zinc-950/75 p-4">
            <div className="flex items-center gap-2 text-sm font-semibold text-zinc-100">
              <CheckCircle2 className="h-4 w-4 text-kas-400" aria-hidden />
              Embeddable KasGate Pay buttons
            </div>
            <p className="mt-2 text-xs leading-relaxed text-zinc-400">
              Copy a one line button snippet from your dashboard and paste it into any Shopify product page, Custom Liquid block, or cart drawer. Shoppers click to pay in KAS while you settle in KAS, USDC, or USDT.
            </p>
          </div>
          <div className="rounded-xl border border-zinc-800 bg-zinc-950/75 p-4">
            <div className="flex items-center gap-2 text-sm font-semibold text-zinc-100">
              <Link2 className="h-4 w-4 text-kas-400" aria-hidden />
              Hosted Checkout Links
            </div>
            <p className="mt-2 text-xs leading-relaxed text-zinc-400">
              Create a reusable Pay Link for any product or invoice amount and paste the URL into Shopify product descriptions, order confirmation messages, or customer emails.
            </p>
          </div>
        </div>

        <div className="mt-5 flex flex-wrap items-center gap-3">
          <Link href={merchantHref} className="btn-primary min-h-[44px] px-5 py-2.5 text-sm" data-shopify-create-pay-link="">
            Create a Pay Link or button
            <ArrowRight className="h-4 w-4" aria-hidden />
          </Link>
          <Link href="/docs/pay" className="btn-secondary min-h-[44px] px-4 py-2.5 text-sm">
            Read KasGate Pay guide
          </Link>
        </div>
      </section>

      <section
        id="advanced-developer"
        aria-labelledby="shopify-advanced-heading"
        data-testid="shopify-advanced-developer"
        className="mt-12 border-t border-zinc-800 pt-10"
      >
        <div className="flex flex-wrap items-center gap-2 text-xs font-medium uppercase tracking-wider text-zinc-400">
          <Code2 className="h-4 w-4 text-kas-400" aria-hidden />
          Advanced / Custom Developer Integration
        </div>
        <h2 id="shopify-advanced-heading" className="mt-2 text-2xl font-semibold text-zinc-100">
          Custom Shopify Payments Partner bridge (Node.js)
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          Only needed if you are an approved Shopify Payments Partner building a native offsite payment method inside Shopify checkout. Most store owners should use the two minute buttons and Checkout Links above.
        </p>

        <GuideStep n={1} id="prerequisites" title="Before you start">
          <p>Make sure you have:</p>
          <ul className="list-disc space-y-2 pl-5">
            <li>A Shopify store, plus a Shopify Partners development store for testing.</li>
            <li>A Shopify app with an offsite payment extension. Payments app extensions need approval as a Shopify Payments Partner.</li>
            <li>The KasGate Pay Shopify bridge running on a public HTTPS host. It is a small Node.js service with no runtime dependencies, and your developer or hosting provider can run it.</li>
            <li>
              A KasGate merchant API key (it starts with <C>kg_</C>). Sign in to your{" "}
              <Link href="/dashboard#dash-pay" className="text-kas-400 hover:text-kas-300">
                KasGate dashboard
              </Link>{" "}
              to find it. You can sign in with a 6 digit email code, a passkey, or your Kaspa wallet, so no crypto wallet is needed to get started.
            </li>
          </ul>
        </GuideStep>

        <GuideStep n={2} id="connect" title="Connect KasGate Pay">
          <GuideList
            items={[
              <>Add the KasGate merchant API key to the bridge settings, together with your Shopify app credentials.</>,
              <>
                Set the offsite payment extension&apos;s payment session URL to <C>https://your-app-host.example.com/shopify/payments/start</C> (use your own bridge address).
              </>,
              <>Install the app on your store. When a shopper chooses KasGate Pay at checkout, Shopify asks the bridge to start the payment and sends the shopper to the hosted KasGate Pay checkout.</>,
            ]}
          />
        </GuideStep>

        <GuideStep n={3} id="branding" title="Checkout and branding setup">
          <GuideList
            items={[
              <>
                Upload the bundled KasGate logo (<C>assets/kasgate-icon.png</C>) as the app icon in your Shopify Partners app listing, and use it wherever checkout branding for KasGate Pay is set.
              </>,
              <>
                Use the bundled Kaspa coin mark (<C>assets/kaspa-icon.png</C>) next to the KasGate logo wherever Kaspa branding is shown.
              </>,
              <>
                Choose how you get paid with the settlement setting: <span className="text-zinc-200">KAS</span>, <span className="text-zinc-200">USDC</span>, or{" "}
                <span className="text-zinc-200">USDT</span>, with direct wallet settlement to your own payout address.
              </>,
            ]}
          />
        </GuideStep>

        <GuideStep n={4} id="webhooks" title="Webhook confirmation">
          <GuideList
            items={[
              <>
                In your KasGate dashboard, create a webhook with the URL <C>https://your-app-host.example.com/webhooks/kasgate</C>, subscribed to <C>payment.detected</C>,{" "}
                <C>payment.confirmed</C>, <C>settlement.completed</C>, and <C>payment.expired</C>.
              </>,
              <>Copy the webhook signing secret into the bridge settings.</>,
              <>When a payment is confirmed on chain, KasGate notifies the bridge automatically, and the bridge tells Shopify to mark the order as paid. You do not need to check payments by hand.</>,
            ]}
          />
        </GuideStep>

        <GuideStep n={5} id="test" title="Test before going live">
          <GuideList
            items={[
              <>
                Run the bridge on <span className="text-zinc-200">Testnet</span> with a Testnet merchant API key and webhook secret.
              </>,
              <>Install the app on your development store in test mode, choose KasGate Pay at checkout, and pay with testnet KAS.</>,
              <>Confirm the order is marked paid in the Shopify admin.</>,
              <>
                When everything works, switch the bridge to <span className="text-zinc-200">Mainnet</span>, replace the API key and webhook secret with your Mainnet ones, create the webhook on
                Mainnet, and place one small real order.
              </>,
            ]}
          />
        </GuideStep>
      </section>

      <p className="mt-10 text-sm text-zinc-400">
        Other ways to get paid:{" "}
        <Link href="/docs/woocommerce" className="text-kas-400 hover:text-kas-300">
          WooCommerce setup guide
        </Link>
        ,{" "}
        <Link href="/docs/pay" className="text-kas-400 hover:text-kas-300">
          KasGate Pay merchant guide
        </Link>
        , and{" "}
        <Link href="/pay" className="text-kas-400 hover:text-kas-300">
          KasGate Pay overview
        </Link>
        .
      </p>

      <GuideSourceLink href={SHOPIFY_PLUGIN_URL} />
    </div>
  );
}
