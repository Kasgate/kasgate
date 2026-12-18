import { ArrowRightLeft, ShieldCheck } from "lucide-react";
import { KasGateMark } from "@/components/kasgate-mark";
import { KaspaCoinMark } from "@/components/kaspa-coin-mark";
import { BetaCapsNotice, TwoOutputBreakdownView } from "@/components/stablecoin-views";
import { HOLD_PROVIDER_STATUSES, LIFECYCLE_STEPS, protocolFeeSompi, twoOutputBreakdown } from "@/lib/kasgate-pay-stablecoin";

/** The auto.js button as it renders on a light page (black button) and on a dark page (white button). */
export function PayButtonPreview() {
  const tiles = [
    { name: "Light page", surface: "bg-white", button: "bg-black text-white border-white/20", caption: "text-zinc-600" },
    { name: "Dark page", surface: "bg-zinc-950 border border-zinc-800", button: "bg-white text-black border-black/10", caption: "text-zinc-400" },
  ];
  return (
    <div className="grid min-w-0 gap-3 sm:grid-cols-2" data-pay-button-preview="">
      {tiles.map((t) => (
        <div key={t.name} className={"flex min-w-0 flex-col items-center gap-3 rounded-xl p-5 " + t.surface}>
          <span className={"inline-flex min-h-[44px] max-w-full items-center gap-2 rounded-[10px] border px-[18px] py-2.5 text-[15px] font-semibold shadow-sm " + t.button} data-preview-button="">
            <span
              className={
                "inline-flex h-[26px] w-[26px] flex-none items-center justify-center rounded-[7px] " +
                (t.name === "Light page"
                  ? "bg-[#0b1a22] shadow-[inset_0_0_0_1px_rgba(143,240,214,0.28)]"
                  : "bg-[#eefaf6] shadow-[inset_0_0_0_1px_rgba(3,18,26,0.12)]")
              }
              aria-hidden
            >
              <KasGateMark className="h-5 w-auto" />
            </span>
            Pay with KasGate Pay
          </span>
          <span className={"text-xs " + t.caption}>{t.name}</span>
        </div>
      ))}
    </div>
  );
}

// Illustrative figures: $49.99 at 1 KAS = $0.10 with MockSwapProvider's 0.5% spread (the live quote replaces them).
const EXAMPLE_USD = "49.99";
const EXAMPLE_BASE_SOMPI = 49_990_000_000n;
const EXAMPLE_X = (EXAMPLE_BASE_SOMPI * 10_000n + 9_949n) / 9_950n;
const EXAMPLE_F = protocolFeeSompi(EXAMPLE_X);

/** /pay: how the non-custodial stablecoin checkout works (Wave 4C, testnet-10 Beta). */
export function StablecoinCheckoutExplainer() {
  const breakdown = twoOutputBreakdown(EXAMPLE_X, EXAMPLE_F, EXAMPLE_X + EXAMPLE_F);
  return (
    <section aria-labelledby="pay-stablecoin" className="card min-w-0 p-4 sm:p-6" data-stablecoin-explainer="">
      <div className="flex flex-wrap items-center gap-2">
        <ArrowRightLeft className="h-5 w-5 text-kas-400" aria-hidden />
        <h2 id="pay-stablecoin" className="text-lg font-semibold text-zinc-50">
          Stablecoin checkout: Direct KAS or USDC on Base
        </h2>
        <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">Testnet-10 Beta</span>
      </div>
      <p className="mt-2 max-w-3xl text-sm text-zinc-400">
        The buyer always pays in KAS. On a stablecoin rail, a fixed-rate swap (MockSwapProvider on testnet-10) turns one buyer transaction into the merchant&apos;s exact USDC amount (USDC on Base is the live stablecoin rail for Mainnet Beta; USDT on BNB, Base, and Solana are coming soon). Nothing is custodied: the buyer&apos;s wallet sends both outputs directly.
      </p>
      <BetaCapsNotice className="mt-4" />
      <div className="mt-5 grid min-w-0 gap-6 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <div className="min-w-0">
          {breakdown ? <TwoOutputBreakdownView breakdown={breakdown} depositAddress={null} treasuryAddress={null} merchantPayoutUsd={EXAMPLE_USD} asset="USDC" /> : null}
          <p className="mt-2 text-xs text-zinc-500">Example only: $49.99 at 1 KAS = $0.10 with a 0.5% swap spread. Every checkout uses its own live fixed-rate quote.</p>
        </div>
        <div className="min-w-0 space-y-4">
          <div>
            <p className="text-sm font-medium text-zinc-100">Swap lifecycle</p>
            <ol className="mt-2 space-y-1.5 text-sm text-zinc-400">
              {LIFECYCLE_STEPS.map((step, i) => (
                <li key={step.status} className="flex items-center gap-2">
                  <span className="inline-flex h-5 w-5 flex-none items-center justify-center rounded-full border border-zinc-700 font-mono text-[11px] text-zinc-300">{i + 1}</span>
                  <span className="font-mono text-xs text-zinc-500">{step.status}</span>
                  <span>{step.label}</span>
                </li>
              ))}
            </ol>
            <ul className="mt-3 space-y-1 text-xs text-zinc-500">
              <li>
                <span className="text-amber-300">{HOLD_PROVIDER_STATUSES.join(" / ")}</span>: a KYC/AML review hold by the swap provider; funds stay with the provider until it clears.
              </li>
              <li>
                <span className="text-orange-300">refunded</span>: the swap did not complete; the KAS goes back to the buyer-owned refund address.
              </li>
              <li>
                <span className="text-orange-300">expired</span>: no valid payment before the quote expired. <span className="text-red-300">failed</span>: the swap could not be completed.
              </li>
            </ul>
          </div>
          <div className="rounded-lg border border-zinc-800 p-3 text-xs text-zinc-400">
            <p className="flex items-center gap-2 font-medium text-zinc-200">
              <ShieldCheck className="h-4 w-4 text-kas-400" aria-hidden />
              Three settlement hashes and the order ID
            </p>
            <p className="mt-1">
              Every finished settlement records the buyer&apos;s KAS txid, the provider&apos;s deposit (payin) tx on Kaspa and the merchant&apos;s USDC/USDT payout hash, so each step can be reconciled independently. The swap provider&apos;s order ID is shown alongside for support lookups.
            </p>
          </div>
          <div className="flex items-center gap-3 rounded-lg border border-zinc-800 p-3 text-xs text-zinc-400">
            <KaspaCoinMark className="h-8 w-8 flex-none" title="Kaspa" />
            <p>The checkout button carries the official KasGate mark. This official Kaspa coin mark from the Kaspa brand kit represents Kaspa on the KAS → USDC flow.</p>
          </div>
        </div>
      </div>
    </section>
  );
}
