"use client";

import { ArrowRight, CheckCircle2, ChevronDown, Clock, Eye, ExternalLink, ShieldCheck, Smartphone, Sparkles, X, Zap } from "lucide-react";
import Link from "next/link";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { IS_TESTNET } from "@/lib/config";
import { fetchLiveKasUsd, formatKasUsdRate } from "@/lib/kas-usd-price";
import { fetchPreviewQuote, previewAmounts, usdOnlyPreview, usdPreview, type PreviewAmounts, type PreviewQuote } from "@/lib/preview-fx";
import { KASPA_NETWORK } from "@/lib/config";
import { buildKaspaQrUri, buildPlainKaspaQrAddress } from "@/lib/kaspa-qr";
import { kasDecimalToSompi } from "@/lib/kaspa-uri";
import { FIAT_CURRENCY_OPTIONS, STABLECOIN_USD_PEG_NOTE, formatFiatAndKas, readStoredPriceCurrency, type FiatCurrency } from "@/lib/fiat-currency";
import { formatCountdown } from "@/lib/pay-links";
import { buildBuyKasWithCardHref, BUY_KAS_WITH_CARD_NOTE, getWalletHandoffFallbackHint, openExternalWithFallback, QR_WALLET_FORMAT_HINT, startWalletHandoffFallback } from "@/lib/pay-phase-c";
import { CopyButton } from "./copy-button";
import { KaspaQrCard } from "./kaspa-qr-card";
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

const SAMPLE_MAINNET_ADDRESS = "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e";
// Checksum valid sample addresses so the canonical kaspa-qr helpers accept them on both networks.
const SAMPLE_TESTNET_ADDRESS = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya";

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

/** Sample merchant shown at the top of the fiat first preview sheet. */
const SAMPLE_MERCHANT_NAME = "Sample Coffee Shop";

/** Sample quote countdown, matching the 15 minute live checkout quote window. */
const PREVIEW_COUNTDOWN_SECONDS = 15 * 60 - 1;

const SETTLEMENT_COPY =
  "Buyers pay in KAS on Kaspa L1, while merchants choose to receive KAS directly or auto settled USDC or USDT.";

export function CheckoutPreviewTrigger({
  className = "btn-secondary min-h-[44px] px-4 py-2 text-sm",
  label = "Preview Live Checkout",
  buyKasEnabled = false,
}: {
  className?: string;
  label?: string;
  /** True when the server has a card purchase redirect configured; otherwise the guide shows a preview only action. */
  buyKasEnabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [selectedItemId, setSelectedItemId] = useState<string>(DEFAULT_PREVIEW_ITEM.id);
  const [rail, setRail] = useState<PreviewRail>("kas");
  const [currency, setCurrency] = useState<FiatCurrency>("USD");
  const titleId = useId();
  const [liveKasUsd, setLiveKasUsd] = useState<number | null>(null);
  const [fxState, setFxState] = useState<{ currency: FiatCurrency; quote: PreviewQuote | null } | null>(null);
  const [secondsLeft, setSecondsLeft] = useState(PREVIEW_COUNTDOWN_SECONDS);
  const [paymentDetailsOpen, setPaymentDetailsOpen] = useState(false);
  const [mounted, setMounted] = useState(false);
  const [buyKasGuideOpen, setBuyKasGuideOpen] = useState(false);
  const [previewBuyKasNotice, setPreviewBuyKasNotice] = useState(false);
  const [kusdtQrMode, setKusdtQrMode] = useState<"amount" | "plain">("amount");
  const [kusdtWalletFallbackVisible, setKusdtWalletFallbackVisible] = useState(false);
  const kusdtFallbackCleanupRef = useRef<(() => void) | null>(null);
  const paymentDetailsId = useId();
  const buyKasPanelId = useId();

  useEffect(() => {
    setMounted(true);
    setCurrency(readStoredPriceCurrency("USD"));
  }, []);

  // Sample countdown: restarts at 14:59 each time the preview opens and ticks down like a live quote.
  useEffect(() => {
    if (!open) return;
    setSecondsLeft(PREVIEW_COUNTDOWN_SECONDS);
    setPaymentDetailsOpen(false);
    setBuyKasGuideOpen(false);
    setPreviewBuyKasNotice(false);
    setKusdtQrMode("amount");
    setKusdtWalletFallbackVisible(false);
    const timer = window.setInterval(() => {
      setSecondsLeft((seconds) => (seconds > 0 ? seconds - 1 : 0));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [open]);

  // Load live rates each time the preview opens or the currency changes. Never substitute a fixed rate.
  useEffect(() => {
    setLiveKasUsd(null);
    setFxState(null);
    if (!open) return;
    const controller = new AbortController();
    let timer: number | undefined;
    if (currency === "USD") {
      fetchLiveKasUsd(controller.signal).then((rate) => {
        if (!controller.signal.aborted) setLiveKasUsd(rate);
      });
    } else {
      const load = () => {
        fetchPreviewQuote(currency, controller.signal).then((result) => {
          if (controller.signal.aborted) return;
          setFxState({ currency, quote: result?.quote ?? null });
          if (result) {
            timer = window.setTimeout(() => {
              setFxState(null);
              load();
            }, result.remainingMs);
          }
        });
      };
      load();
    }
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [open, currency]);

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

  const fxQuote = currency !== "USD" && fxState?.currency === currency ? fxState.quote : null;
  const amountsFor = (usd: number): PreviewAmounts =>
    currency === "USD"
      ? usdPreview(usd, liveKasUsd)
      : fxQuote
        ? previewAmounts(usd, currency, fxQuote.usd_fiat_rate, fxQuote.kas_usd_rate) ?? usdOnlyPreview(usd)
        : usdOnlyPreview(usd);
  const selectedAmounts = amountsFor(selectedItem.usd);
  const isLiveRate = selectedAmounts.kasUri !== "";
  const usdPerKas = isLiveRate ? (fxQuote ? Number(fxQuote.kas_usd_rate) : liveKasUsd) : null;
  // Payment URIs must carry a plain decimal amount: wallets and kasDecimalToSompi reject thousands separators.
  const kasAmountForUri = selectedAmounts.kasUri;
  const sampleAddress = IS_TESTNET ? SAMPLE_TESTNET_ADDRESS : SAMPLE_MAINNET_ADDRESS;

  // Exact preview sompi derived from the ungrouped URI amount (never the grouped display amount).
  const previewSompi = useMemo(() => {
    try {
      return kasAmountForUri ? kasDecimalToSompi(kasAmountForUri) : null;
    } catch {
      return null;
    }
  }, [kasAmountForUri]);

  // Canonical amount carrying URI built by kaspa-qr, which validates the network HRP and rejects double prefixes.
  const previewUri = useMemo(() => {
    if (isKusdt) {
      return `${sampleAddress}?amount=${selectedItem.usd.toFixed(2)}&asset=kusdt-tn10&label=KasGatePreview`;
    }
    if (previewSompi === null) return sampleAddress;
    try {
      return buildKaspaQrUri({ address: sampleAddress, amountSompi: previewSompi, network: KASPA_NETWORK, outputCount: 1 });
    } catch {
      return sampleAddress;
    }
  }, [isKusdt, previewSompi, sampleAddress, selectedItem.usd]);

  useEffect(() => {
    kusdtFallbackCleanupRef.current?.();
    kusdtFallbackCleanupRef.current = null;
    setKusdtWalletFallbackVisible(false);
    return () => {
      kusdtFallbackCleanupRef.current?.();
      kusdtFallbackCleanupRef.current = null;
    };
  }, [previewUri, open]);

  function handleKusdtOpenWalletClick() {
    kusdtFallbackCleanupRef.current?.();
    setKusdtWalletFallbackVisible(false);
    kusdtFallbackCleanupRef.current = startWalletHandoffFallback(() => {
      setKusdtWalletFallbackVisible(true);
    });
  }

  const plainPreviewAddress = useMemo(() => {
    try {
      return buildPlainKaspaQrAddress({ address: sampleAddress, network: KASPA_NETWORK, outputCount: 1 });
    } catch {
      return sampleAddress;
    }
  }, [sampleAddress]);

  const previewFormatted = formatFiatAndKas({
    fiatAmount: selectedAmounts.fiatAmount,
    fiatCurrency: selectedAmounts.fiatCurrency,
    sompi: previewSompi,
  });
  const kasAmount = previewSompi !== null && previewFormatted.kas ? previewFormatted.kas.slice(0, -4) : "";
  const usdTotal = previewFormatted.fiat;
  const buyKasHref = buildBuyKasWithCardHref(selectedItem.usd.toFixed(2));
  const lockedRateText = usdPerKas !== null
    ? "$" + formatKasUsdRate(usdPerKas) + " per KAS (live rate)" +
      (fxQuote ? ", 1 " + fxQuote.fiat_currency + " = " + fxQuote.usd_fiat_rate + " USD" : "")
    : "Live rate unavailable";
  const settlementRailText = isKusdt
    ? "kUSDT on Kaspa (Testnet 10)"
    : isStablePayout
      ? `${activeRailOption.payoutAsset} auto settlement on ${activeRailOption.payoutNetwork}`
      : "Direct KAS on Kaspa L1";
  const outputsNote = isStablePayout
    ? "Single output to conversion deposit (0% on chain fee)"
    : "Single output straight to merchant address";

  const merchantPayout = isStablePayout
    ? `~$${selectedItem.usd.toFixed(2)} ${activeRailOption.payoutAsset} on ${activeRailOption.payoutNetwork}`
    : isKusdt
      ? `${selectedItem.usd.toFixed(2)} kUSDT on Kaspa`
      : isLiveRate
        ? `${kasAmount} KAS on Kaspa`
        : "Amount unavailable until a live rate loads";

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
        onClick={() => { setLiveKasUsd(null); setFxState(null); setOpen(true); }}
        className={className}
        data-checkout-preview-trigger=""
      >
        <Eye className="h-4 w-4" aria-hidden />
        {label}
      </button>

      {open && mounted ? createPortal(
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

            <div
              className="mt-5 rounded-xl border border-zinc-800 bg-zinc-950/80 p-4 text-center sm:p-5"
              data-preview-fiat-hero=""
            >
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="font-medium text-teal-300" data-preview-hero-merchant="">
                  {SAMPLE_MERCHANT_NAME}
                </span>
                <span
                  className="inline-flex items-center gap-1 rounded-full border border-zinc-800 bg-zinc-900 px-2.5 py-0.5 font-mono text-zinc-200"
                  data-preview-hero-countdown=""
                >
                  <Clock className="h-3 w-3 text-teal-400" aria-hidden />
                  {formatCountdown(secondsLeft)}
                </span>
              </div>
              <p
                className="mt-3 inline-flex rounded-full border border-amber-500/40 bg-amber-500/10 px-2.5 py-0.5 text-[11px] font-medium text-amber-100"
                data-preview-only-badge=""
              >
                Preview only: sample checkout, no real funds move
              </p>
              <p className="mt-3 text-xs uppercase tracking-wider text-zinc-500">Total due</p>
              <p className="mt-1 text-4xl font-bold tracking-tight text-zinc-50 sm:text-5xl" data-preview-fiat-total="">
                {usdTotal}
              </p>
              {(isKusdt || isLiveRate) ? (
              <p className="mt-2 font-mono text-base font-medium text-zinc-300" data-preview-kas-secondary="">
                {isKusdt ? `${selectedItem.usd.toFixed(2)} kUSDT` : `${kasAmount} KAS`}
              </p>
              ) : null}
              <p className="mt-1 text-xs text-zinc-400" data-preview-hero-item="">
                {selectedItem.label}
              </p>
            </div>

            <div className="mt-5 grid min-w-0 gap-5 md:grid-cols-2">
              <div className="min-w-0 space-y-4">
                <div>
                  <div className="mb-3">
                    <label htmlFor="previewCurrencySelect" className="text-xs font-medium uppercase tracking-wider text-zinc-400">
                      Display currency
                    </label>
                    <select
                      id="previewCurrencySelect"
                      className="input mt-1.5 w-full text-xs"
                      value={currency}
                      onChange={(e) => setCurrency(e.target.value as FiatCurrency)}
                      data-previewCurrencySelect=""
                    >
                      {FIAT_CURRENCY_OPTIONS.map((c) => (
                        <option key={c.code} value={c.code}>
                          {c.code} ({c.name})
                        </option>
                      ))}
                    </select>
                    {isStablePayout && currency !== "USD" ? (
                      <p className="mt-1 text-[11px] text-zinc-400">{STABLECOIN_USD_PEG_NOTE}</p>
                    ) : null}
                  </div>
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
                              : (() => {
                                  const amount = amountsFor(item.usd);
                                  const formatted = formatFiatAndKas({ fiatAmount: amount.fiatAmount, fiatCurrency: amount.fiatCurrency, kasAmount: amount.kasUri || null });
                                  return formatted.kas ?? formatted.fiat;
                                })()}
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

              <div className="flex min-w-0 flex-col gap-4" data-preview-sheet="">
                <div className="min-w-0 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 text-center">
                  <p className="text-[11px] text-zinc-500" data-preview-rate={isKusdt ? "kusdt" : isLiveRate ? "live" : "unavailable"}>
                    {isKusdt
                      ? "Testnet 10 stablecoin preview"
                      : "Buyer pays in KAS on Kaspa L1"}
                  </p>
                  <p className="sr-only" data-preview-amount="">
                    {isKusdt ? `${selectedItem.usd.toFixed(2)} kUSDT` : isLiveRate ? `${kasAmount} KAS` : usdTotal}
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

                {!isKusdt && previewSompi !== null ? (
                  <div className="min-w-0" data-preview-qr-card="kas">
                    <KaspaQrCard
                      mode="single"
                      address={sampleAddress}
                      amountSompi={previewSompi}
                      network={KASPA_NETWORK}
                      title="Preview QR code"
                      hideSompiInline
                      testId="checkout-preview-qr-card"
                    />
                    <p className="mt-2 text-center text-[11px] text-zinc-500" data-preview-qr-note="">
                      Preview only: this sample address cannot receive funds.
                    </p>
                  </div>
                ) : !isKusdt ? (
                  <div className="min-w-0 rounded-xl border border-zinc-800 bg-zinc-950/70 p-4 text-center text-xs text-zinc-400" data-preview-qr-card="unavailable">
                    Preview only: a live rate is needed to show a KAS payment amount.
                  </div>
                ) : (
                  <div
                    className="min-w-0 space-y-4 rounded-xl border border-zinc-800 bg-zinc-950/70 p-4"
                    data-preview-qr-card="kusdt"
                    data-testid="checkoutPreviewKusdtQrCard"
                  >
                    <div className="flex flex-col items-center gap-3">
                      <a
                        href={previewUri}
                        onClick={handleKusdtOpenWalletClick}
                        className="btn-primary w-full justify-center py-3 text-base font-semibold sm:w-auto sm:px-5 sm:py-2.5 sm:text-sm"
                        data-preview-open-wallet=""
                      >
                        <Smartphone className="h-4 w-4" aria-hidden />
                        Open in Kaspa wallet
                      </a>
                      {kusdtWalletFallbackVisible ? (
                        <p
                          className="max-w-sm rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-center text-xs leading-relaxed text-amber-100"
                          role="status"
                          data-preview-wallet-fallback-hint=""
                        >
                          {getWalletHandoffFallbackHint(previewUri, IS_TESTNET)}
                        </p>
                      ) : null}
                      <div className="rounded-xl bg-white p-2.5 shadow-inner">
                        <QrCode
                          value={kusdtQrMode === "plain" ? plainPreviewAddress : previewUri}
                          size={160}
                          label={
                            kusdtQrMode === "plain"
                              ? "Preview plain address QR code"
                              : "Interactive checkout preview QR code"
                          }
                          testId="checkout-preview-qr"
                        />
                      </div>
                      <div className="flex flex-col items-center gap-1.5 text-center">
                        <div className="inline-flex rounded-lg border border-zinc-800 bg-zinc-900 p-0.5 text-xs" role="group" aria-label="QR code format">
                          <button
                            type="button"
                            onClick={() => setKusdtQrMode("amount")}
                            aria-pressed={kusdtQrMode === "amount"}
                            data-preview-qr-mode="amount"
                            className={
                              "rounded-md px-2.5 py-1 font-medium transition " +
                              (kusdtQrMode === "amount" ? "bg-teal-500/20 text-teal-200" : "text-zinc-400 hover:text-zinc-200")
                            }
                          >
                            Amount QR
                          </button>
                          <button
                            type="button"
                            onClick={() => setKusdtQrMode("plain")}
                            aria-pressed={kusdtQrMode === "plain"}
                            data-preview-qr-mode="plain"
                            className={
                              "rounded-md px-2.5 py-1 font-medium transition " +
                              (kusdtQrMode === "plain" ? "bg-teal-500/20 text-teal-200" : "text-zinc-400 hover:text-zinc-200")
                            }
                          >
                            Plain address QR
                          </button>
                        </div>
                        <p className="max-w-xs text-xs leading-relaxed text-zinc-300" data-preview-wallet-format-hint="">
                          {QR_WALLET_FORMAT_HINT}
                        </p>
                        <p className="max-w-xs text-xs leading-relaxed text-zinc-400" data-preview-plain-fallback-note="">
                          Wallet rejects amount links? Scan the plain address QR or copy address and exact KAS below.
                        </p>
                      </div>
                    </div>
                    <div className="space-y-2 rounded-lg border border-zinc-800 bg-zinc-900/60 p-3 text-left">
                      <div className="min-w-0">
                        <p className="text-[11px] uppercase tracking-wider text-zinc-500">Kaspa address</p>
                        <p className="mt-0.5 break-all font-mono text-xs text-zinc-200">{plainPreviewAddress}</p>
                      </div>
                      <div className="min-w-0">
                        <p className="text-[11px] uppercase tracking-wider text-zinc-500">Exact amount</p>
                        <p className="mt-0.5 font-mono text-sm font-semibold text-zinc-100">{selectedItem.usd.toFixed(2)} kUSDT</p>
                      </div>
                    </div>
                    <p className="text-center text-[11px] text-zinc-500">Preview only: this sample address cannot receive funds.</p>
                  </div>
                )}

                <div className="rounded-xl border border-zinc-800 bg-zinc-950/60" data-preview-payment-details="">
                  <button
                    type="button"
                    onClick={() => setPaymentDetailsOpen((value) => !value)}
                    aria-expanded={paymentDetailsOpen}
                    aria-controls={paymentDetailsId}
                    data-preview-payment-details-toggle=""
                    className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs font-medium text-zinc-300 transition hover:text-zinc-100"
                  >
                    <span>Payment details</span>
                    <ChevronDown
                      className={"h-4 w-4 text-zinc-400 transition-transform " + (paymentDetailsOpen ? "rotate-180" : "")}
                      aria-hidden
                    />
                  </button>
                  {paymentDetailsOpen ? (
                    <div
                      id={paymentDetailsId}
                      data-preview-payment-details-panel=""
                      className="space-y-2 border-t border-zinc-800 px-4 py-3 text-xs text-zinc-400"
                    >
                      {!isKusdt && previewSompi !== null ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>Exact sompi</span>
                          <span className="font-mono text-zinc-200" data-preview-sompi="">
                            {previewSompi.toString()} sompi
                          </span>
                        </div>
                      ) : null}
                      {!isKusdt ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>Locked rate</span>
                          <span className="font-mono text-zinc-200" data-preview-locked-rate="">
                            {lockedRateText}
                          </span>
                        </div>
                      ) : null}
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span>Settlement rail</span>
                        <span className="text-zinc-200" data-preview-details-rail={activeRail}>
                          {settlementRailText}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span>Outputs and fee</span>
                        <span className="text-right text-zinc-200" data-preview-outputs-note="">
                          {outputsNote}
                        </span>
                      </div>
                      <div className="min-w-0">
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
                  ) : null}
                </div>

                {!isKusdt ? (
                  <div className="rounded-xl border border-zinc-800 bg-zinc-950/60" data-preview-buy-kas="">
                    <button
                      type="button"
                      onClick={() => setBuyKasGuideOpen((value) => !value)}
                      aria-expanded={buyKasGuideOpen}
                      aria-controls={buyKasPanelId}
                      data-preview-dont-have-kas-toggle=""
                      className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs font-medium text-zinc-300 transition hover:text-zinc-100"
                    >
                      <span>Don&apos;t have KAS yet?</span>
                      <ChevronDown
                        className={"h-4 w-4 text-zinc-400 transition-transform " + (buyKasGuideOpen ? "rotate-180" : "")}
                        aria-hidden
                      />
                    </button>
                    {buyKasGuideOpen ? (
                      <div
                        id={buyKasPanelId}
                        data-preview-dont-have-kas-panel=""
                        className="space-y-3 border-t border-zinc-800 px-4 py-3.5"
                      >
                        <ol className="list-decimal space-y-1.5 pl-4 text-xs leading-relaxed text-zinc-300" data-preview-dont-have-kas-steps="">
                          <li>Buy KAS with card through our non custodial fiat on ramp partner in a new tab.</li>
                          <li>
                            Send the exact KAS amount to this payment address or your own Kaspa wallet, then return to
                            this open invoice tab.
                          </li>
                        </ol>
                        <div className="flex flex-wrap gap-2">
                          <CopyButton value={plainPreviewAddress} label="Copy payment address" className="text-xs" />
                          {kasAmountForUri ? <CopyButton value={kasAmountForUri} label="Copy exact KAS amount" className="text-xs" /> : null}
                        </div>
                        {buyKasEnabled ? (
                          <a
                            href={buyKasHref}
                            target="_blank"
                            rel="noopener noreferrer"
                            onClick={(e) => {
                              e.preventDefault();
                              openExternalWithFallback(buyKasHref);
                            }}
                            className="btn-secondary w-full justify-center text-sm"
                            data-preview-buy-kas-link=""
                          >
                            <ExternalLink className="h-4 w-4" aria-hidden />
                            Buy KAS with card
                          </a>
                        ) : (
                          <>
                            <button
                              type="button"
                              onClick={() => setPreviewBuyKasNotice(true)}
                              className="btn-secondary w-full justify-center text-sm"
                              data-preview-buy-kas-state="preview"
                            >
                              <ExternalLink className="h-4 w-4" aria-hidden />
                              Buy KAS with card
                            </button>
                            {previewBuyKasNotice ? (
                              <p
                                className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-100"
                                role="status"
                                data-preview-buy-kas-feedback=""
                              >
                                Preview mode only: live checkout opens the non custodial card on ramp with your USD total prefilled.
                              </p>
                            ) : null}
                          </>
                        )}
                        <p className="text-xs leading-relaxed text-zinc-400" data-preview-buy-kas-note="">
                          {buyKasEnabled
                            ? `${BUY_KAS_WITH_CARD_NOTE} Opens our non custodial fiat on ramp partner in a new tab so this preview stays open.`
                            : "Preview only: in a live checkout this opens our non custodial fiat on ramp partner in a new tab so the checkout tab and countdown timer stay open."}
                        </p>
                      </div>
                    ) : null}
                  </div>
                ) : null}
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
        </div>,
        document.body,
      ) : null}
    </>
  );
}
