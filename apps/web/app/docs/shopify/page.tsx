import type { Metadata } from "next";
import Link from "next/link";
import { C, GuideBrand, GuideBreadcrumb, GuideList, GuideSourceLink, GuideStep } from "@/components/merchant-guide";
import { SHOPIFY_PLUGIN_URL, ShopifyLogo } from "@/components/pay-surfaces";
import { IS_TESTNET } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "KasGate Pay for Shopify: setup guide",
  description: "Step by step setup for store owners: connect KasGate Pay as an offsite payment method at Shopify checkout, set up branding, settle in KAS, USDC, or USDT, and test on a development store.",
  path: "/docs/shopify",
});

export default function ShopifyGuidePage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <GuideBreadcrumb label="Shopify" />
      <div className="mt-4">
        <GuideBrand logo={<ShopifyLogo className="h-8 w-7" />} />
      </div>
      <h1 className="mt-5 text-3xl font-bold tracking-tight text-zinc-50">Set up KasGate Pay for Shopify</h1>
      <p className="mt-4 text-zinc-400">
        A plain English guide for store owners. Connect KasGate Pay to your Shopify checkout so shoppers can pay with KAS, and get paid in KAS, USDC, or USDT with direct wallet settlement.
        {IS_TESTNET ? " This site runs on Kaspa testnet-10, where test KAS has no value." : ""}
      </p>

      <GuideStep n={1} id="prerequisites" title="Before you start">
        <p>Make sure you have:</p>
        <ul className="list-disc space-y-2 pl-5">
          <li>A Shopify store, plus a Shopify Partners development store for testing.</li>
          <li>A Shopify app with an offsite payments extension. Payments app extensions need approval as a Shopify Payments Partner.</li>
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
              Set the offsite payments extension&apos;s payment session URL to <C>https://your-app-host.example.com/shopify/payments/start</C> (use your own bridge address).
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
