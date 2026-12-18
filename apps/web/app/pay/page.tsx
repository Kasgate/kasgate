import { ArrowRight, BadgeCheck, Coins, Layers, ShieldCheck } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { KasGateMark } from "@/components/kasgate-mark";
import { KasGatePaySandbox } from "@/components/kasgate-pay-sandbox";
import { PayFeePreviewDemo } from "@/components/pay-fee-preview-demo";
import { PayButtonPreview, StablecoinCheckoutExplainer } from "@/components/pay-stablecoin-explainer";

export const metadata: Metadata = {
  title: "KasGate Pay (Testnet Demo)",
  description:
    "Try KasGate Pay on Kaspa testnet-10: a one-line script that detects prices, opens an Apple Pay-like checkout, and issues a kasgate-receipt-v1.",
};

const POINTS = [
  { icon: Layers, title: "One line of HTML", body: "Add auto.js and every price on the page gets a Pay with KasGate Pay button." },
  { icon: Coins, title: "Direct KAS or stablecoins", body: "Buyers choose Direct KAS or USDC on Base, live for Mainnet Beta; USDT on BNB, Base, and Solana are coming soon. Stablecoin rails pay the merchant the exact amount (Beta)." },
  { icon: ShieldCheck, title: "Any Kaspa wallet", body: "Buyers scan a kaspa: QR code with Kaspium, Kaspa NG or Tangem, or pay in one click with KasWare. Non-custodial: no keys are ever requested." },
  { icon: BadgeCheck, title: "Signed receipts", body: "Every completed checkout returns a kasgate-receipt-v1 you can store and verify." },
] as const;

export default function KasGatePayPage() {
  return (
    <div className="mx-auto max-w-6xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-2">
        <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">Kaspa testnet-10 only</span>
        <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400">auto.js v1.0.0</span>
      </div>
      <div className="mt-4 flex items-center gap-3 sm:gap-4" data-product-brand="">
        <KasGateMark className="h-10 w-auto flex-none sm:h-14" />
        <h1 className="min-w-0 text-3xl font-bold tracking-tight text-zinc-50 sm:text-5xl">
          Try <span className="text-kas-400">KasGate Pay</span>
        </h1>
      </div>
      <p className="mt-4 max-w-3xl text-lg text-zinc-400">
        A one-line checkout for any web page. Buyers pay in KAS; you choose how you are paid. This sandbox runs on testnet-10: test KAS has no value and no real funds move.
      </p>
      <div className="mt-6 flex flex-wrap gap-3">
        <a href="#pay-store" className="btn-primary px-5 py-2.5">
          Open the sandbox store
          <ArrowRight className="h-4 w-4" aria-hidden />
        </a>
        <Link href="/docs/pay" className="btn-secondary px-5 py-2.5">
          60-second merchant guide
        </Link>
      </div>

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

      <div className="mt-12">
        <KasGatePaySandbox />
      </div>
    </div>
  );
}
