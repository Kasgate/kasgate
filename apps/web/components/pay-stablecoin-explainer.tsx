import { ArrowRightLeft, ShieldCheck } from "lucide-react";
import { KaspaCoinMark } from "@/components/kaspa-coin-mark";
import { TwoOutputBreakdownView } from "@/components/stablecoin-views";
import { IS_TESTNET } from "@/lib/config";
import { HOLD_PROVIDER_STATUSES, LIFECYCLE_STEPS, twoOutputBreakdown } from "@/lib/kasgate-pay-stablecoin";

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
            <KaspaCoinMark className="h-[18px] w-[18px] flex-none" />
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
const EXAMPLE_F = 0n;

/** /pay: how the non custodial stablecoin checkout works (Wave 4C, Testnet 10 Preview). */
export function StablecoinCheckoutExplainer() {
  const breakdown = twoOutputBreakdown(EXAMPLE_X, EXAMPLE_F, EXAMPLE_X + EXAMPLE_F, 0);
  return (
    <section aria-labelledby="pay-stablecoin" className="card min-w-0 scroll-mt-24 p-4 sm:p-6" data-stablecoin-explainer="">
      <div className="flex flex-wrap items-center gap-2">
        <ArrowRightLeft className="h-5 w-5 text-kas-400" aria-hidden />
        <h2 id="pay-stablecoin" className="scroll-mt-24 text-lg font-semibold text-zinc-50">
          Stablecoin checkout: Direct KAS, USDC on Base, USDT on Base, USDT on BNB &amp; Solana
        </h2>
        {IS_TESTNET ? (
          <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">Testnet 10 Preview</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Live on Mainnet</span>
        )}
      </div>
      <p className="mt-2 max-w-3xl text-sm text-zinc-400">
        The buyer always pays in KAS via a single-output plain-address Kaspa QR that works with every Kaspa wallet. On a stablecoin rail, a locked fixed-rate quote {IS_TESTNET ? "(simulated on testnet-10) " : ""}turns one buyer transaction into the merchant&apos;s exact USDC or USDT payout on Base, BNB Smart Chain, or Solana (including USDT on Base). There is a 0% on-chain KasGate protocol fee; the locked quote includes conversion, network, and swap liquidity partner costs, and KasGate never custodies funds.
      </p>
      <p className="mt-4 rounded-lg border border-amber-700/60 bg-amber-950/40 px-3 py-2 text-xs font-medium text-amber-200" data-testnet-caps="">
        Testnet caps: $250 per checkout, $2,500 per merchant per day, $10,000 global per day.
        {IS_TESTNET ? " Kaspa Testnet 10 only." : ""}
      </p>
      <div className="mt-5 grid min-w-0 gap-6 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <div className="min-w-0">
          {breakdown ? <TwoOutputBreakdownView breakdown={breakdown} depositAddress={null} treasuryAddress={null} merchantPayoutUsd={EXAMPLE_USD} asset="USDC / USDT" feeBps={0} /> : null}
          <p className="mt-2 text-xs text-zinc-500">Example only: $49.99 at 1 KAS = $0.10. Every checkout uses its own live fixed-rate quote (includes conversion, network, and swap liquidity partner costs; 0% on-chain KasGate protocol fee).</p>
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
            <p>The checkout button carries the official Kaspa coin mark from the Kaspa brand kit.</p>
          </div>
        </div>
      </div>
    </section>
  );
}
