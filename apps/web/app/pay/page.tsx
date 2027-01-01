import { ArrowRight, BadgeCheck, Coins, CreditCard, Layers, ShieldCheck } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { BlockDagBackground } from "@/components/blockdag-background";
import { PayoutHelpLinks } from "@/components/payout-help-links";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { CheckoutPreviewTrigger } from "@/components/checkout-preview-modal";
import { CodeBlock } from "@/components/code-block";
import { KasGateHexagonLogo } from "@/components/kasgate-hexagon-logo";
import { KasGatePaySandbox } from "@/components/kasgate-pay-sandbox";
import { PayFeePreviewDemo } from "@/components/pay-fee-preview-demo";
import { PaySuiteHighlights, PaySurfaces } from "@/components/pay-surfaces";
import { PayButtonPreview, StablecoinCheckoutExplainer } from "@/components/pay-stablecoin-explainer";
import { IS_TESTNET } from "@/lib/config";
import { buildEmbedSnippet, getRail } from "@/lib/kasgate-pay";
import { JsonLd } from "@/components/json-ld";
import { BUY_KAS_WITH_CARD_NOTE, BUY_KAS_WITH_CARD_PATH } from "@/lib/pay-phase-c";
import { isFiatBuyEnabled } from "@/lib/server/fiat-redirect";
import { pageMetadata, softwareApplicationJsonLd } from "@/lib/seo";
import { merchantCtaHref, STORE_ONBOARDING_PATH } from "@/lib/store-onboarding";
import { readSessionToken } from "@/lib/server/session";

export const metadata: Metadata = pageMetadata({ ...(IS_TESTNET
  ? {
      title: "KasGate Pay (Testnet Demo)",
      description:
        "Try KasGate Pay on Kaspa Testnet 10: get paid online and in your store with prices in your local currency.",
    }
  : {
      title: "KasGate Pay",
      description:
        "KasGate Pay: get paid online and in your store with low fees, fast payments, and prices in your local currency.",
    }), path: "/pay" });

const POINTS = [
  { icon: Layers, title: "One line of HTML", body: "Add auto.js and every price on the page gets a Pay with KasGate Pay button." },
  { icon: Coins, title: "Direct KAS or stablecoins", body: "Buyers choose Direct KAS, USDC on Base, USDT on Base, USDT on BNB, or USDT on Solana, all live on Kaspa mainnet. Stablecoin rails settle directly to your wallet." },
  { icon: ShieldCheck, title: "Any Kaspa wallet", body: "Buyers scan a kaspa: QR code with Kaspium, Kaspa NG or Tangem, or pay in one click with KasWare. Non custodial: no keys are ever requested." },
  { icon: BadgeCheck, title: "Signed receipts", body: "Every completed checkout returns a kasgate-receipt-v1 you can store and verify." },
] as const;

/** Mainnet: the live one-line embed (no sandbox store, no simulated payments). */
const MAINNET_EMBED = buildEmbedSnippet({ merchant: "My Store", settlement: "usdc:base", address: getRail("usdc:base").sampleAddress });

function MainnetIntegration() {
  return (
    <section id="pay-embed" aria-labelledby="pay-embed-heading" className="mt-12 min-w-0 scroll-mt-20" data-pay-live-integration="">
      <h2 id="pay-embed-heading" className="text-lg font-semibold text-zinc-50">
        Add KasGate Pay to your site
      </h2>
      <p className="mb-3 mt-1 text-sm text-zinc-400">
        Paste this one line before {"</body>"} and replace the merchant name and settlement address with yours. Every price on the page then gets a{" "}
        <span className="font-medium text-zinc-200">Pay with KasGate Pay</span> button. Buyers pay in KAS on Kaspa mainnet; payments are live and settle onchain.
      </p>
      <CodeBlock code={MAINNET_EMBED} title="html" />
      <ol className="mt-4 list-decimal space-y-1.5 pl-5 text-sm text-zinc-400">
        <li>
          Mark prices with <code className="font-mono text-zinc-300">data-kasgate-price</code>, schema.org markup, or a <code className="font-mono text-zinc-300">kasgate-price</code> class.
        </li>
        <li>
          Set <code className="font-mono text-zinc-300">data-settlement</code> to <code className="font-mono text-zinc-300">kas:kaspa</code> (Direct KAS),{" "}
          <code className="font-mono text-zinc-300">usdc:base</code> (USDC on Base), <code className="font-mono text-zinc-300">usdt:base</code> (USDT on Base), <code className="font-mono text-zinc-300">usdt:bnb</code> (USDT on BNB), or{" "}
          <code className="font-mono text-zinc-300">usdt:solana</code> (USDT on Solana), with your address on that rail in <code className="font-mono text-zinc-300">data-address</code>.
        </li>
        <li>
          Listen for the <code className="font-mono text-zinc-300">kasgate-pay:receipt</code> event and verify the signed receipt on your server before fulfilling an order.
        </li>
      </ol>
      <div className="mt-5 flex flex-wrap gap-3">
        <Link href="/onboarding" className="btn-primary px-5 py-2.5">
          Get started
          <ArrowRight className="h-4 w-4" aria-hidden />
        </Link>
        <Link href="/docs/pay" className="btn-secondary px-5 py-2.5">
          Full merchant guide
        </Link>
      </div>
      <p className="mt-4 text-xs text-zinc-500" data-checkout-consent="">
        By paying you agree to the{" "}
        <Link href="/legal/terms" className="text-kas-400 hover:underline">
          Terms
        </Link>{" "}
        and the{" "}
        <Link href="/legal/risk" className="text-kas-400 hover:underline">
          Risk Disclosure
        </Link>
        . Every checkout shows the fee preview before you sign.
      </p>
            <p className="mt-4 text-xs text-zinc-400" data-payout-after-signup="">You can add how you get paid after signup.</p>
        <PayoutHelpLinks className="mt-2.5" />
      </section>
  );
}

// Read the runtime env var on every request so the link follows the server configuration without a rebuild.
export const dynamic = "force-dynamic";

export default async function KasGatePayPage() {
  const buyKasEnabled = isFiatBuyEnabled();
  const signedIn = (await readSessionToken()) !== null;
  const merchantHref = merchantCtaHref(signedIn, "/dashboard#dash-pay");
  return (
    <div className="retail-subtle blockdag-page">
      <BlockDagBackground />
      <div className="mx-auto max-w-6xl px-4 py-12">
      <JsonLd data={softwareApplicationJsonLd("pay")} />
      <div className="flex flex-wrap items-center gap-2">
        {IS_TESTNET ? (
          <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">Kaspa testnet-10 only</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Kaspa mainnet</span>
        )}
        <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400">auto.js v1.0.0</span>
      </div>
      <p className="mt-4 text-sm font-medium text-kas-300">The Payment Layer for Humans and AI</p>
      <div className="mt-4 flex items-center gap-3 sm:gap-4" data-product-brand="">
        <KasGateHexagonLogo className="h-10 w-auto flex-none sm:h-14" />
        <h1 className="min-w-0 text-3xl font-bold tracking-tight text-zinc-50 sm:text-5xl">
          {IS_TESTNET ? "Try " : ""}
          <span className="text-kas-400">KasGate Pay</span>
        </h1>
      </div>
      <p className="mt-4 max-w-3xl text-lg text-zinc-400">
        {IS_TESTNET
          ? "Get paid with payment links, QR codes at your counter, WooCommerce, Shopify, or your own website. Set prices in your local currency. This sandbox uses test coins with no value, and no real money moves."
          : "Get paid with payment links, QR codes at your counter, WooCommerce, Shopify, or your own website. Set prices in your local currency, and your money goes directly to you."}
      </p>
      <div className="mt-6 flex flex-wrap gap-3">
        <Link href={STORE_ONBOARDING_PATH} className="btn-primary px-5 py-2.5" data-pay-cta="setup">
          Set up KasGate Pay
          <ArrowRight className="h-4 w-4" aria-hidden />
        </Link>
        {IS_TESTNET ? (
          <a href="#pay-store" className="btn-secondary px-5 py-2.5">
            Open the sandbox store
          </a>
        ) : null}
        <CheckoutPreviewTrigger className="btn-secondary min-h-[44px] px-5 py-2.5" />
        <Link href="/docs/pay" className="btn-secondary px-5 py-2.5">
          60 second merchant guide
        </Link>
      </div>

      <div className="mt-5 flex justify-center sm:mt-8" data-hero-powered-by="">
        <PoweredByKaspa />
      </div>
      <p className="mt-3 text-sm text-zinc-400" data-pay-seller-faq="">
        New to KasGate?{" "}
        <Link href="/docs/pay#seller-faq" className="text-kas-400 hover:text-kas-300">
          Read common questions from store owners
        </Link>
        .
      </p>

      <PaySuiteHighlights className="mt-8 rounded-xl border border-zinc-800 bg-zinc-950/40 p-4 sm:p-5" merchantHref={merchantHref} />

      <PaySurfaces className="retail-page mt-6" merchantHref={merchantHref} />

      <ul className="mt-10 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {POINTS.map(({ icon: Icon, title, body }) => (
          <li key={title} className="card min-w-0 p-4">
            <Icon className="h-5 w-5 text-kas-400" aria-hidden />
            <p className="mt-3 font-medium text-zinc-100">{title}</p>
            <p className="mt-1 text-sm text-zinc-400">{body}</p>
          </li>
        ))}
      </ul>

      <div className="mt-10 min-w-0">
        <p className="mb-3 text-sm font-medium text-zinc-300">The Pay with KasGate Pay button</p>
        <PayButtonPreview />
      </div>

      <div className="mt-10">
        <StablecoinCheckoutExplainer />
      </div>

      <div className="mt-10">
        <PayFeePreviewDemo />
      </div>

      {buyKasEnabled ? (
      <div className="mt-12 max-w-xl rounded-xl border border-zinc-800 bg-zinc-950/60 p-4" data-testid="buy-kas-with-card">
        <a
          href={BUY_KAS_WITH_CARD_PATH}
          target="_blank"
          rel="noopener noreferrer"
          className="btn-secondary inline-flex min-h-[40px] items-center gap-1.5 px-4 text-sm"
          data-testid="buy-kas-with-card-link"
        >
          <CreditCard className="h-4 w-4" aria-hidden />
          Buy KAS with card
        </a>
        <p className="mt-2 text-xs leading-relaxed text-zinc-400" data-testid="buy-kas-with-card-note">
          {BUY_KAS_WITH_CARD_NOTE}
        </p>
      </div>
      ) : null}

      {IS_TESTNET ? (
        <div className="mt-12">
          <KasGatePaySandbox />
        </div>
      ) : (
        <MainnetIntegration />
      )}
      </div>
    </div>
  );
}
