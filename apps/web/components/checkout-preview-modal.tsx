"use client";

import { ArrowRight, CheckCircle2, Eye, ExternalLink, ShieldCheck, Sparkles, X, Zap } from "lucide-react";
import Link from "next/link";
import { useEffect, useId, useMemo, useState } from "react";
import { IS_TESTNET } from "@/lib/config";
import { ILLUSTRATIVE_USD_PER_KAS, fetchLiveKasUsd, formatKasAmountForUri, formatKasFromUsd, formatKasUsdRate } from "@/lib/kas-usd-price";
import { QrCode } from "./qr-code";

interface PreviewItem {
  id: string;
  label: string;
  usd: number;
}

const DEFAULT_PREVIEW_ITEM: PreviewItem = { id: "coffee", label: "$12 Coffee & Pastry", usd: 12 };

const PREVIEW_ITEMS: readonly PreviewItem[] = [
  DEFAULT_PREVIEW_ITEM,
  { id: "license", label: "$49 Digital License", usd: 49 },
  { id: "deposit", label: "$199 Consulting Deposit", usd: 199 },
];

/** Illustrative rate used for the preview calculator while the live rate loads or when it is unavailable. */
const PREVIEW_USD_PER_KAS = ILLUSTRATIVE_USD_PER_KAS;

const SAMPLE_MAINNET_ADDRESS = "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e";
const SAMPLE_TESTNET_ADDRESS = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq39t5z3c";

type PreviewRail = "kas" | "usdc:base" | "usdt:base" | "usdt:bnb" | "usdt:solana" | "kusdt";

interface PreviewRailOption {
  id: PreviewRail;
  label: string;
  /** Asset the merchant receives. */
  payoutAsset: "KAS" | "USDC" | "USDT" | "kUSDT";
  /** Network the merchant payout lands on. */
  payoutNetwork: string;
  /** kUSDT on Kaspa is offered on Testnet 10 only. */
  testnetOnly?: boolean;
}

/** Live merchant payout rails. Buyers always pay in KAS on Kaspa L1 (except the Testnet 10 kUSDT preview). */
const PREVIEW_RAILS: readonly PreviewRailOption[] = [
  { id: "kas", label: "Kaspa (KAS)", payoutAsset: "KAS", payoutNetwork: "Kaspa" },
  { id: "usdc:base", label: "USDC (Base)", payoutAsset: "USDC", payoutNetwork: "Base" },
  { id: "usdt:base", label: "USDT (Base)", payoutAsset: "USDT", payoutNetwork: "Base" },
  { id: "usdt:bnb", label: "USDT (BNB)", payoutAsset: "USDT", payoutNetwork: "BNB" },
  { id: "usdt:solana", label: "USDT (Solana)", payoutAsset: "USDT", payoutNetwork: "Solana" },
  { id: "kusdt", label: "kUSDT (Kaspa)", payoutAsset: "kUSDT", payoutNetwork: "Kaspa", testnetOnly: true },
];

const DEFAULT_PREVIEW_RAIL: PreviewRailOption = { id: "kas", label: "Kaspa (KAS)", payoutAsset: "KAS", payoutNetwork: "Kaspa" };

const SETTLEMENT_COPY =
  "Buyers pay in KAS on Kaspa L1, while merchants choose to receive KAS directly or auto settled USDC or USDT.";

export function CheckoutPreviewTrigger({
  className = "btn-secondary min-h-[44px] px-4 py-2 text-sm",
  label = "Preview Live Checkout",
}: {
  className?: string;
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const [selectedItemId, setSelectedItemId] = useState<string>(DEFAULT_PREVIEW_ITEM.id);
  const [rail, setRail] = useState<PreviewRail>("kas");
  const titleId = useId();
  const [liveKasUsd, setLiveKasUsd] = useState<number | null>(null);

  // Load the live KAS/USD rate each time the preview opens; null keeps the illustrative rate.
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    fetchLiveKasUsd(controller.signal).then((rate) => {
      if (!controller.signal.aborted) setLiveKasUsd(rate);
    });
    return () => controller.abort();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  const visibleRails = useMemo(() => PREVIEW_RAILS.filter((option) => IS_TESTNET || !option.testnetOnly), []);
  // kUSDT can never become the active rail outside Testnet 10.
  const activeRail: PreviewRail = rail === "kusdt" && !IS_TESTNET ? "kas" : rail;
  const activeRailOption = useMemo(
    () => visibleRails.find((option) => option.id === activeRail) ?? DEFAULT_PREVIEW_RAIL,
    [visibleRails, activeRail],
  );
  const isKusdt = activeRail === "kusdt";
  const isStablePayout = activeRailOption.payoutAsset === "USDC" || activeRailOption.payoutAsset === "USDT";

  const selectedItem = useMemo(
    () => PREVIEW_ITEMS.find((item) => item.id === selectedItemId) ?? DEFAULT_PREVIEW_ITEM,
    [selectedItemId],
  );

  const isLiveRate = liveKasUsd !== null;
  const usdPerKas = liveKasUsd ?? PREVIEW_USD_PER_KAS;
  const kasFor = (usd: number) => formatKasFromUsd(usd, usdPerKas);
  const kasAmount = useMemo(() => formatKasFromUsd(selectedItem.usd, usdPerKas), [selectedItem.usd, usdPerKas]);
  // Payment URIs must carry a plain decimal amount: wallets and kasDecimalToSompi reject thousands separators.
  const kasAmountForUri = useMemo(() => formatKasAmountForUri(selectedItem.usd, usdPerKas), [selectedItem.usd, usdPerKas]);
  const sampleAddress = IS_TESTNET ? SAMPLE_TESTNET_ADDRESS : SAMPLE_MAINNET_ADDRESS;

  const previewUri = useMemo(() => {
    if (isKusdt) {
      return `${sampleAddress}?amount=${selectedItem.usd.toFixed(2)}&asset=kusdt-tn10&label=KasGatePreview`;
    }
    return `${sampleAddress}?amount=${kasAmountForUri}&label=KasGatePreview`;
  }, [isKusdt, kasAmountForUri, sampleAddress, selectedItem.usd]);

  const merchantPayout = isStablePayout
    ? `~$${selectedItem.usd.toFixed(2)} ${activeRailOption.payoutAsset} on ${activeRailOption.payoutNetwork}`
    : isKusdt
      ? `${selectedItem.usd.toFixed(2)} kUSDT on Kaspa`
      : `${kasAmount} KAS on Kaspa`;

  const flowSteps: readonly string[] = isStablePayout
    ? [
        "1. Buyer pays the KAS amount on Kaspa L1 from any Kaspa wallet",
        "2. Instant DAG confirmation and signed receipt",
        `3. Merchant receives auto settled ${activeRailOption.payoutAsset} on ${activeRailOption.payoutNetwork} in the chosen wallet`,
      ]
    : isKusdt
      ? [
          "1. Customer pays kUSDT directly from any Kaspa wallet",
          "2. Instant DAG confirmation and signed receipt",
          "3. kUSDT lands directly in your Kaspa wallet",
        ]
      : [
          "1. Buyer pays in KAS on Kaspa L1 from any Kaspa wallet",
          "2. Instant DAG confirmation and signed receipt",
          "3. Direct non custodial KAS settlement straight to the merchant Kaspa wallet",
        ];

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className={className}
        data-checkout-preview-trigger=""
      >
        <Eye className="h-4 w-4" aria-hidden />
        {label}
      </button>

      {open ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-3 backdrop-blur-sm sm:p-6"
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          data-checkout-preview-modal=""
          onClick={(e) => {
            if (e.target === e.currentTarget) setOpen(false);
          }}
        >
          <div className="relative max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl border border-zinc-700 bg-zinc-950 p-4 shadow-2xl sm:p-6">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="badge border-kas-700 bg-kas-950/70 font-mono text-[11px] text-kas-300">
                    Interactive Preview
                  </span>
                  <span className="badge border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-300">
                    {IS_TESTNET ? "Testnet 10" : "Mainnet"}
                  </span>
                </div>
                <h2 id={titleId} className="mt-2 text-lg font-semibold text-zinc-50 sm:text-xl">
                  KasGate Pay checkout preview
                </h2>
                <p className="mt-1 text-xs text-zinc-400">
                  Preview only. No real funds move here. Pick an item and a merchant payout rail to see what your buyers experience.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                aria-label="Close checkout preview"
                data-checkout-preview-close=""
                className="btn-ghost shrink-0 p-2 text-zinc-400 hover:text-zinc-100"
              >
                <X className="h-4 w-4" aria-hidden />
              </button>
            </div>

            <div className="mt-5 grid min-w-0 gap-5 md:grid-cols-2">
              <div className="min-w-0 space-y-4">
                <div>
                  <p className="text-xs font-medium uppercase tracking-wider text-zinc-400">1. Sample item</p>
                  <div className="mt-2 flex flex-col gap-2" role="group" aria-label="Select sample item">
                    {PREVIEW_ITEMS.map((item) => {
                      const active = item.id === selectedItem.id;
                      return (
                        <button
                          key={item.id}
                          type="button"
                          aria-pressed={active}
                          data-preview-item={item.id}
                          onClick={() => setSelectedItemId(item.id)}
                          className={
                            "flex min-h-[40px] items-center justify-between rounded-lg border px-3 py-2 text-left text-xs font-medium transition " +
                            (active
                              ? "border-kas-500 bg-kas-500/15 text-kas-100"
                              : "border-zinc-800 bg-zinc-900/70 text-zinc-300 hover:border-zinc-600")
                          }
                        >
                          <span className="truncate">{item.label}</span>
                          <span className="shrink-0 font-mono text-[11px] text-kas-300">
                            {isKusdt
                              ? `${item.usd.toFixed(2)} kUSDT`
                              : `${kasFor(item.usd)} KAS`}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div>
                  <p className="text-xs font-medium uppercase tracking-wider text-zinc-400">2. Settlement rail</p>
                  <p className="mt-1 text-[11px] leading-relaxed text-zinc-400" data-preview-settlement-copy="">
                    {SETTLEMENT_COPY}
                    {IS_TESTNET ? " On Testnet 10 you can also preview kUSDT on Kaspa." : ""}
                  </p>
                  <div className="mt-2 flex flex-wrap gap-2" role="group" aria-label="Select settlement rail">
                    {visibleRails.map((option) => {
                      const active = activeRail === option.id;
                      return (
                        <button
                          key={option.id}
                          type="button"
                          aria-pressed={active}
                          data-preview-rail={option.id}
                          onClick={() => setRail(option.id)}
                          className={
                            "inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition " +
                            (active
                              ? "border-kas-500 bg-kas-500/15 text-kas-100"
                              : "border-zinc-800 bg-zinc-900 text-zinc-300 hover:border-zinc-600")
                          }
                        >
                          {option.id === "kas" ? (
                            <Zap className="h-3.5 w-3.5 text-kas-300" aria-hidden />
                          ) : option.id === "kusdt" ? (
                            <Sparkles className="h-3.5 w-3.5 text-kas-300" aria-hidden />
                          ) : null}
                          {option.label}
                          {option.testnetOnly ? (
                            <span className="rounded border border-zinc-700 px-1 font-mono text-[10px] text-zinc-400">
                              Testnet 10
                            </span>
                          ) : null}
                        </button>
                      );
                    })}
                  </div>
                  {!IS_TESTNET ? (
                    <p className="mt-2 text-[11px] leading-relaxed text-zinc-500" data-preview-mainnet-note="">
                      kUSDT on Kaspa is available on Testnet 10 only.
                    </p>
                  ) : null}
                </div>

                <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-3" data-preview-flow={activeRail}>
                  <p className="text-xs font-medium text-zinc-200">Non custodial settlement flow</p>
                  <ol className="mt-2 space-y-1.5 text-xs text-zinc-400">
                    {flowSteps.map((step) => (
                      <li key={step} className="flex items-start gap-2">
                        <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-kas-400" aria-hidden />
                        <span>{step}</span>
                      </li>
                    ))}
                  </ol>
                </div>
              </div>

              <div className="flex min-w-0 flex-col items-center justify-between rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 text-center">
                <div className="w-full min-w-0">
                  <p className="text-xs text-zinc-400">{selectedItem.label}</p>
                  <p className="mt-1 font-mono text-2xl font-bold text-kas-300" data-preview-amount="">
                    {isKusdt
                      ? `${selectedItem.usd.toFixed(2)} kUSDT`
                      : `${kasAmount} KAS`}
                  </p>
                  <p className="mt-0.5 text-[11px] text-zinc-500" data-preview-rate={isKusdt ? "kusdt" : isLiveRate ? "live" : "illustrative"}>
                    {isKusdt
                      ? "Testnet 10 stablecoin preview"
                      : isLiveRate
                        ? `Buyer pays in KAS on Kaspa L1. Live rate: $${formatKasUsdRate(usdPerKas)} per KAS`
                        : `Buyer pays in KAS on Kaspa L1. Illustrative preview at $${PREVIEW_USD_PER_KAS.toFixed(2)} per KAS`}
                  </p>
                  {!isKusdt ? (
                    <p className="mt-2 text-xs text-zinc-300" data-preview-merchant-payout={activeRail}>
                      Merchant receives{" "}
                      <span className="font-mono font-semibold text-kas-200">{merchantPayout}</span>
                      {isStablePayout ? ", auto settled to the chosen wallet" : ", direct to the merchant Kaspa wallet"}
                    </p>
                  ) : (
                    <p className="mt-2 text-xs text-zinc-300" data-preview-merchant-payout={activeRail}>
                      Merchant receives <span className="font-mono font-semibold text-kas-200">{merchantPayout}</span>
                    </p>
                  )}
                </div>

                <div className="my-4 rounded-xl bg-white p-2.5 shadow-inner">
                  <QrCode
                    value={sampleAddress}
                    size={160}
                    label="Interactive checkout preview QR code"
                    testId="checkout-preview-qr"
                  />
                </div>

                <div className="w-full min-w-0 text-left">
                  <p className="text-[11px] font-medium text-zinc-400">
                    {isKusdt ? "Sample kUSDT payment URI" : "Sample KAS payment URI on Kaspa L1"}
                  </p>
                  <code
                    className="mt-1 block max-w-full overflow-x-auto rounded-md border border-zinc-800 bg-zinc-950 px-2.5 py-1.5 font-mono text-[11px] text-zinc-300"
                    data-preview-uri=""
                  >
                    {previewUri}
                  </code>
                </div>
              </div>
            </div>

            <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-zinc-800 pt-4">
              <div className="flex items-center gap-1.5 text-xs text-zinc-400">
                <ShieldCheck className="h-4 w-4 shrink-0 text-kas-400" aria-hidden />
                <span>Zero custody. Your keys stay with you.</span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {IS_TESTNET ? (
                  <Link
                    href="/pay#pay-store"
                    onClick={() => setOpen(false)}
                    className="btn-secondary min-h-[40px] px-3.5 text-xs"
                    data-preview-sandbox-cta=""
                  >
                    Open Testnet 10 Sandbox
                    <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                  </Link>
                ) : (
                  <a
                    href="https://testnet.kasgate.app/pay"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-secondary min-h-[40px] px-3.5 text-xs"
                    data-preview-sandbox-cta=""
                  >
                    Open Testnet 10 Sandbox
                    <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                  </a>
                )}
                <Link
                  href="/onboarding"
                  onClick={() => setOpen(false)}
                  className="btn-primary min-h-[40px] px-4 text-xs"
                >
                  Create free merchant account
                  <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                </Link>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
