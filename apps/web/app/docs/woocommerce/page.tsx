import type { Metadata } from "next";
import { Download } from "lucide-react";
import { GuidedStoreSetupDocsNote } from "@/components/guided-store-setup-docs-note";
import Link from "next/link";
import { GuidedStoreSetupCta } from "@/components/guided-store-setup-cta";
import { C, GuideBrand, GuideBreadcrumb, GuideList, GuideSourceLink, GuideStep } from "@/components/merchant-guide";
import { WOOCOMMERCE_PLUGIN_URL, WooCommerceLogo } from "@/components/pay-surfaces";
import { IS_TESTNET } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "KasGate Pay for WooCommerce: setup guide",
  description: "Step by step setup for store owners: download and install the KasGate Pay for WooCommerce plugin ZIP, connect your merchant API key and webhook, choose KAS, USDC, or USDT payouts, and test an order.",
  path: "/docs/woocommerce",
});

export default function WooCommerceGuidePage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-2 sm:py-12">
      <div className="hidden sm:block">
        <GuideBreadcrumb label="WooCommerce" />
      </div>
      <div className="mt-1 sm:mt-4">
        <GuideBrand logo={<WooCommerceLogo className="h-7 w-auto" />} />
      </div>
      <h1 className="mt-2 text-2xl font-bold tracking-tight text-zinc-50 sm:mt-5 sm:text-3xl">Set up KasGate Pay for WooCommerce</h1>
      <p className="mt-2 text-sm text-zinc-400 sm:mt-4 sm:text-base">
        A plain English guide for store owners. Add KasGate Pay to your WooCommerce checkout so shoppers can pay with KAS, and get paid in KAS, USDC, or USDT with direct wallet settlement. No coding is needed.
        {IS_TESTNET ? " This site runs on Kaspa Testnet 10, where test KAS has no value." : ""}
      </p>

      <GuidedStoreSetupCta platform="woocommerce" className="mt-4 sm:mt-6" />

      <GuidedStoreSetupDocsNote platform="woocommerce" className="mt-4 sm:mt-6" />

      <section
        aria-labelledby="woo-download-heading"
        data-testid="woocommerce-download-hero"
        className="card mt-3 border-[#72b9a8]/45 bg-[linear-gradient(135deg,rgba(114,185,168,0.10),transparent_60%)] p-4 sm:mt-6 sm:p-6"
      >
        <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <h2 id="woo-download-heading" className="text-lg font-semibold text-zinc-50">
              Download the WordPress plugin
            </h2>
            <p className="mt-1 text-sm text-zinc-300">
              Install straight from WordPress admin in three quick steps.
            </p>
          </div>
          <a
            href="/downloads/woocommerce-kasgate-pay.zip"
            download="woocommerce-kasgate-pay.zip"
            className="btn-primary min-h-[44px] shrink-0 px-5 py-2.5 text-sm"
            data-testid="woocommerce-zip-download"
          >
            <Download className="h-4 w-4" aria-hidden />
            Download plugin ZIP
          </a>
        </div>
        <ol className="mt-4 grid gap-2 text-xs text-zinc-300 sm:grid-cols-3">
          <li className="rounded-lg border border-zinc-800/90 bg-zinc-950/60 px-3 py-2">
            <span className="font-semibold text-kas-300">1. Download</span> <C>woocommerce-kasgate-pay.zip</C> above.
          </li>
          <li className="rounded-lg border border-zinc-800/90 bg-zinc-950/60 px-3 py-2">
            <span className="font-semibold text-kas-300">2. Upload</span> in <C>Plugins &gt; Add New &gt; Upload Plugin</C>.
          </li>
          <li className="rounded-lg border border-zinc-800/90 bg-zinc-950/60 px-3 py-2">
            <span className="font-semibold text-kas-300">3. Activate</span> and paste your merchant API key.
          </li>
        </ol>
      </section>

      <GuideStep n={1} id="prerequisites" title="Before you start">
        <p>Make sure you have:</p>
        <ul className="list-disc space-y-2 pl-5">
          <li>A WordPress store with WooCommerce installed and active (WordPress 6.2 or newer, WooCommerce 8.2 or newer, PHP 8.1 or newer).</li>
          <li>Your store currency set to one of these: USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK and RON. KasGate Pay uses your store currency and locks the quote for 900 seconds. JPY amounts are whole numbers. If your store uses another currency, KasGate Pay shows a notice in its settings and accepts only orders priced in USD, without converting other prices. USDC and USDT payouts remain pegged to USD.</li>
          <li>HTTPS turned on for your store, so payment confirmations can reach it.</li>
          <li>
            A KasGate merchant API key (it starts with <C>kg_</C>). Sign in to your{" "}
            <Link href="/dashboard#dash-pay" className="text-kas-400 hover:text-kas-300">
              KasGate dashboard
            </Link>{" "}
            to find it. You can sign in with a 6 digit email code, a passkey, or your Kaspa wallet, so no crypto wallet is needed to get started.
          </li>
        </ul>
      </GuideStep>

      <GuideStep n={2} id="install" title="Install the plugin">
        <GuideList
          items={[
            <>
              Download{" "}
              <a
                href="/downloads/woocommerce-kasgate-pay.zip"
                download="woocommerce-kasgate-pay.zip"
                className="text-kas-400 hover:text-kas-300 hover:underline"
              >
                <C>woocommerce-kasgate-pay.zip</C>
              </a>{" "}
              directly from this page.
            </>,
            <>
              In WordPress admin, go to <C>Plugins &gt; Add New &gt; Upload Plugin</C>.
            </>,
            <>
              Choose the ZIP file, click <C>Install Now</C>, then click <C>Activate</C> to turn on <span className="text-zinc-200">KasGate Pay for WooCommerce</span>.
            </>,
          ]}
        />
      </GuideStep>

      <GuideStep n={3} id="configure" title="Configure the settings">
        <p>
          Open <C>WooCommerce &gt; Settings &gt; Payments &gt; KasGate Pay</C>.
        </p>
        <GuideList
          items={[
            <>
              Tick <C>Enable/Disable</C> to turn KasGate Pay on at checkout.
            </>,
            <>
              Set <C>Network</C> to <span className="text-zinc-200">Testnet</span> first, so you can try everything with free test KAS before switching to{" "}
              <span className="text-zinc-200">Mainnet</span>.
            </>,
            <>
              Paste your merchant API key into <C>Merchant API Key</C>.
            </>,
            <>
              In your KasGate dashboard, create a webhook with the URL <C>https://yourstore.com/?wc-api=kasgate_pay_webhook</C> (use your own store address). Subscribe it to{" "}
              <C>payment.detected</C>, <C>payment.confirmed</C>, <C>settlement.completed</C>, and <C>payment.expired</C>.
            </>,
            <>
              Copy the webhook signing secret (it starts with <C>whsec_</C> and is shown once) into <C>Webhook Signing Secret</C>.
            </>,
            <>
              Choose your payout under <C>Settlement Asset</C>: <span className="text-zinc-200">KAS</span>, <span className="text-zinc-200">USDC</span>, or{" "}
              <span className="text-zinc-200">USDT</span>. KAS is paid to your Kaspa address, and USDC or USDT is paid to the stablecoin payout address on record with KasGate.
            </>,
            <>
              Leave <C>Gateway URL</C> and <C>Hosted Checkout Base URL</C> empty to use the defaults, then save.
            </>,
          ]}
        />
      </GuideStep>

      <GuideStep n={4} id="test" title="Test an order">
        <GuideList
          items={[
            <>Place a test order in your store and choose KasGate Pay at checkout. You are sent to the hosted KasGate Pay checkout.</>,
            <>Pay with testnet KAS from a Kaspa wallet.</>,
            <>
              KasGate confirms the payment on chain and notifies your store automatically. Check that the order moves from <C>Pending payment</C> to <C>Processing</C> or{" "}
              <C>Completed</C>, and that the order notes show the payment was detected and confirmed.
            </>,
            <>
              When you are happy, set <C>Network</C> to <span className="text-zinc-200">Mainnet</span>, replace the API key and webhook secret with your Mainnet ones, create the webhook on
              Mainnet with the same store URL, and place one small real order.
            </>,
          ]}
        />
      </GuideStep>

      <p className="mt-10 text-sm text-zinc-400">
        Other ways to get paid:{" "}
        <Link href="/docs/shopify" className="text-kas-400 hover:text-kas-300">
          Shopify setup guide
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

      <GuideSourceLink href={WOOCOMMERCE_PLUGIN_URL} />
    </div>
  );
}
