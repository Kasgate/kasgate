import { AlertTriangle, CheckCircle2, Clock, ShieldAlert, XCircle } from "lucide-react";
import {
  betaCapsNotice,
  BETA_CAPS,
  describeSwapStatus,
  feeRuleText,
  formatSompiAsKas,
  LIFECYCLE_STEPS,
  settlementHashes,
  swapSpreadSompi,
  type BetaCaps,
  type StablecoinSettlement,
  type StatusTone,
  type TwoOutputBreakdown,
} from "@/lib/kasgate-pay-stablecoin";
import { IS_TESTNET } from "@/lib/config";
import { CopyButton } from "./copy-button";

/** Stablecoin limits notice ($250 per checkout, $2,500 per merchant per day, $10,000 global per day by default). */
export function BetaCapsNotice({ caps = BETA_CAPS, className = "" }: { caps?: BetaCaps; className?: string }) {
  return (
    <p className={"rounded-lg border border-amber-700/60 bg-amber-950/40 px-3 py-2 text-xs font-medium text-amber-200 " + className} data-beta-caps="">
      {betaCapsNotice(caps)}{IS_TESTNET ? " Kaspa testnet-10 only." : ""}
    </p>
  );
}

function grouped(n: bigint): string {
  return n.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** The atomic 2-output payment: Output 1 to the swap provider's deposit, Output 2 (protocol fee) to the KasGate treasury. */
export function TwoOutputBreakdownView({
  breakdown,
  depositAddress,
  treasuryAddress,
  merchantPayoutUsd,
  asset,
  feeBps,
  feeMinSompi,
  spreadBps,
}: {
  breakdown: TwoOutputBreakdown;
  depositAddress: string | null;
  treasuryAddress: string | null;
  merchantPayoutUsd: string;
  asset: string;
  feeBps?: number;
  feeMinSompi?: bigint;
  spreadBps?: number;
}) {
  const feeRule = feeRuleText(feeBps, feeMinSompi);
  const noFee = breakdown.protocolFeeSompi === 0n;
  const spread = spreadBps === undefined ? null : swapSpreadSompi(breakdown.swapInputSompi, spreadBps);
  const allOutputs = [
    { n: 1, title: "Swap deposit (liquidity partner)", kas: breakdown.swapInputKas, sompi: breakdown.swapInputSompi, address: depositAddress, pending: "Issued when the settlement opens", note: noFee ? "Plain address Kaspa QR (works with every Kaspa wallet). Locked fixed rate quote includes conversion, network, and swap liquidity partner costs." : "Fixed rate reverse quote; the swap spread is inside this output." },
    { n: 2, title: "KasGate protocol fee", kas: breakdown.protocolFeeKas, sompi: breakdown.protocolFeeSompi, address: treasuryAddress, pending: "KasGate treasury", note: breakdown.feeIsMinimum ? feeRule + ": the minimum applies." : feeRule + ": the percentage of output 1 applies." },
  ];
  const outputs = noFee ? allOutputs.slice(0, 1) : allOutputs;
  return (
    <div className="min-w-0 space-y-3" data-two-output="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm font-medium text-zinc-100">{noFee ? "One Kaspa transaction, one output (0% onchain protocol fee)" : "One Kaspa transaction, two outputs"}</p>
        <span className="badge border-kas-700 bg-kas-900/40 text-kas-200">Buyer pays all</span>
      </div>
      <ol className={noFee ? "grid min-w-0 gap-3" : "grid min-w-0 gap-3 md:grid-cols-2"}>
        {outputs.map((o) => (
          <li key={o.n} className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3" data-output={o.n}>
            <p className="text-xs uppercase tracking-wide text-zinc-500">
              Output {o.n} · {o.title}
            </p>
            <p className="mt-1 font-mono text-lg font-semibold text-zinc-50">{o.kas} KAS</p>
            <p className="font-mono text-xs text-zinc-500">{grouped(o.sompi)} sompi</p>
            <div className="mt-2 flex min-w-0 items-center gap-2">
              <code className={"min-w-0 flex-1 rounded bg-zinc-900 px-2 py-1 text-[11px] text-zinc-300 " + (o.address ? "break-all" : "break-words")}>{o.address ?? o.pending}</code>
              {o.address ? <CopyButton value={o.address} label="" /> : null}
            </div>
            <p className="mt-2 text-xs text-zinc-500">{o.note}</p>
          </li>
        ))}
      </ol>
      <dl className="grid min-w-0 gap-1 rounded-lg border border-zinc-800 px-3 py-2 text-xs" data-fee-lines="">
        {spread !== null ? (
          <div className="flex flex-wrap justify-between gap-2" data-fee-line="swap_spread">
            <dt className="text-zinc-400">Swap spread (inside Output 1, from the fixed rate quote)</dt>
            <dd className="font-mono text-zinc-200">{formatSompiAsKas(spread)} KAS</dd>
          </div>
        ) : null}
        <div className="flex flex-wrap justify-between gap-2" data-fee-line="kasgate_fee">
          <dt className="text-zinc-400">KasGate fee</dt>
          <dd className="font-mono text-zinc-200">{noFee ? "0 KAS (0% on each payment)" : breakdown.protocolFeeKas + " KAS"}</dd>
        </div>
        <div className="flex flex-wrap justify-between gap-2" data-fee-line="network_fee">
          <dt className="text-zinc-400">Kaspa network fee</dt>
          <dd className="text-zinc-200">At cost, paid by the buyer&apos;s wallet</dd>
        </div>
      </dl>
      <div className="flex flex-wrap items-baseline justify-between gap-2 rounded-lg border border-zinc-800 px-3 py-2">
        <span className="text-sm text-zinc-400">Total the buyer sends</span>
        <span className="font-mono text-base font-semibold text-zinc-50">{breakdown.totalKas} KAS</span>
      </div>
      <p className="text-xs text-zinc-400">
        Buyer pays all: {noFee ? "one single output goes" : "both outputs go"} in ONE {IS_TESTNET ? "testnet-10" : "Kaspa mainnet"} transaction. The merchant receives exactly{" "}
        <span className="font-medium text-zinc-200">{"$" + merchantPayoutUsd + " " + asset}</span>; KasGate never custodies funds.
        {breakdown.consistent ? null : <span className="ml-1 text-red-300">The figures do not add up; do not pay.</span>}
      </p>
    </div>
  );
}

const TONE_CLASS: Record<StatusTone, string> = {
  neutral: "border-zinc-700 bg-zinc-900 text-zinc-200",
  progress: "border-sky-700/70 bg-sky-950/40 text-sky-200",
  hold: "border-amber-600 bg-amber-950/50 text-amber-100",
  success: "border-emerald-700 bg-emerald-950/40 text-emerald-200",
  warning: "border-orange-700 bg-orange-950/40 text-orange-200",
  danger: "border-red-800 bg-red-950/40 text-red-200",
};

/** waiting -> confirming -> exchanging -> sending -> finished, plus the verifying / AML hold, refunded, expired and failed states. */
export function SwapLifecycle({ status, providerStatus, errorMessage }: { status: string; providerStatus: string | null; errorMessage?: string | null }) {
  const view = describeSwapStatus(status, providerStatus);
  const Icon = view.hold ? ShieldAlert : view.tone === "success" ? CheckCircle2 : view.tone === "danger" ? XCircle : view.tone === "warning" ? AlertTriangle : Clock;
  return (
    <div className="min-w-0 space-y-3" data-swap-status={view.status} data-swap-hold={view.hold ? "true" : "false"}>
      <div className={"flex gap-3 rounded-lg border px-3 py-2 " + TONE_CLASS[view.tone]} role="status" aria-live="polite">
        <Icon className="mt-0.5 h-4 w-4 flex-none" aria-hidden />
        <div className="min-w-0 text-sm">
          <p className="font-medium">{view.title}</p>
          <p className="mt-0.5 text-xs opacity-90">{view.detail}</p>
          {errorMessage && view.terminal && view.status !== "finished" ? <p className="mt-1 break-words text-xs opacity-80">{errorMessage}</p> : null}
        </div>
      </div>
      <ol className="grid grid-cols-1 gap-2 sm:grid-cols-5" aria-label="Swap progress">
        {LIFECYCLE_STEPS.map((step, i) => {
          const done = view.step === 5 || (view.step >= 0 && i < view.step);
          const active = !view.terminal && i === view.step;
          return (
            <li
              key={step.status}
              aria-current={active ? "step" : undefined}
              className={
                "flex min-w-0 items-center gap-2 rounded-md border px-2 py-1.5 text-xs " +
                (done ? "border-kas-700 bg-kas-900/30 text-kas-200" : active ? (view.hold ? "border-amber-600 text-amber-200" : "border-sky-600 text-sky-200") : "border-zinc-800 text-zinc-500")
              }
            >
              <span className="font-mono">{done ? "✓" : i + 1}</span>
              <span className="min-w-0 truncate">{step.label}</span>
            </li>
          );
        })}
      </ol>
    </div>
  );
}

/** buyer_kas_txid, swap_order_id, swap_tx_hash (provider deposit) and merchant_stablecoin_tx_hash with copy buttons. */
export function SettlementHashes({ settlement }: { settlement: Pick<StablecoinSettlement, "rail" | "buyer_kas_txid" | "swap_order_id" | "swap_tx_hash" | "merchant_stablecoin_tx_hash"> }) {
  return (
    <dl className="min-w-0 divide-y divide-zinc-800 rounded-lg border border-zinc-800" data-settlement-hashes="">
      {settlementHashes(settlement).map((row) => (
        <div key={row.key} className="min-w-0 px-3 py-2" data-hash={row.key}>
          <dt className="flex flex-wrap items-center justify-between gap-2 text-xs text-zinc-500">
            <span>{row.chain ? row.label + " · " + row.chain : row.label}</span>
            {row.value ? <CopyButton value={row.value} label="Copy" /> : <span className="badge border-zinc-700 bg-zinc-900 text-zinc-400">Pending</span>}
          </dt>
          <dd className="mt-1 break-all font-mono text-xs text-zinc-200" title={row.value ?? undefined}>
            {row.value ?? "—"}
          </dd>
        </div>
      ))}
    </dl>
  );
}
