"use client";

import {
  Check,
  Delete,
  Lock,
  Moon,
  Receipt,
  RefreshCw,
  Sun,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { GATEWAY_PUBLIC_URL } from "@/lib/config";
import { isKaspaPayAddress } from "@/lib/kasgate-pay";
import { buildCanonicalKaspaUri, sompiToKasDecimal } from "@/lib/kaspa-uri";
import { FIAT_CURRENCY_OPTIONS, formatFiatAndKas, readStoredPriceCurrency, type FiatCurrency } from "@/lib/fiat-currency";
import {
  formatCountdown,
  formatFiatDisplay,
  mergeSession,
  resolveDisplayState,
  sessionCountdownExpiry,
  sessionSignedReceiptHref,
  parseSompiSafe,
  type PayDisplayState,
  type PaySessionV2,
  type PaymentLinkSettlementAsset,
} from "@/lib/pay-links";
import {
  applyKeypadKey,
  applyKeypadPreset,
  effectivePosQrSompi,
  formatCentsUsd,
  formatPosFiat,
  isValidPosMerchantId,
  isValidPosPin,
  keypadToChargeAmount,
  POS_PRESET_AMOUNTS,
  posPaymentView,
  shortTxHash,
  shouldShowPosRefreshQuote,
  sumConfirmedReceiptCents,
  type PosReceipt,
  type PosUnlockSession,
} from "@/lib/pos";
import { classifyPayout409Error, type Payout409Info } from "@/lib/walletless";
import { CopyButton } from "./copy-button";
import { ExchangePaySteps } from "./exchange-pay-steps";
import { PayoutRequiredBanner } from "./payout-required-banner";
import { KasGateMark } from "./kasgate-mark";
import { KaspaLogo } from "./kaspa-logo";
import { QrCode } from "./qr-code";
import { ErrorBanner, Spinner } from "./ui";

const SOUND_STORAGE_KEY = "kg_pos_sound_enabled";
const THEME_STORAGE_KEY = "kg_pos_theme";

interface PosHttpError extends Error {
  status?: number;
  code?: string;
  retryAfter?: number;
}

async function posApiFetch<T>(
  url: string,
  init?: { method?: string; body?: unknown },
): Promise<T> {
  const res = await fetch(url, {
    method: init?.method ?? "GET",
    credentials: "same-origin",
    cache: "no-store",
    headers: init?.body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
  });

  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = null;
  }

  if (!res.ok) {
    const obj = parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : {};
    const msg =
      typeof obj.error === "string" ? obj.error : "Request failed (HTTP " + res.status + ").";
    const err = new Error(msg) as PosHttpError;
    err.status = res.status;
    if (typeof obj.code === "string") err.code = obj.code;
    const retryHeader = res.headers.get("retry-after");
    if (retryHeader && /^\d{1,5}$/.test(retryHeader.trim())) {
      err.retryAfter = Number(retryHeader.trim());
    }
    throw err;
  }

  return parsed as T;
}

/** Synthesizes a clean two-tone confirmation chime using the Web Audio API (zero external files). */
function playConfirmationChime(): void {
  if (typeof window === "undefined") return;
  const AudioCtx =
    window.AudioContext ||
    (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!AudioCtx) return;
  try {
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const notes: readonly [number, number, number][] = [
      [880, 0, 0.14],
      [1318.51, 0.11, 0.24],
    ];
    for (const [freq, startOffset, duration] of notes) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + startOffset);
      gain.gain.setValueAtTime(0.0001, now + startOffset);
      gain.gain.exponentialRampToValueAtTime(0.18, now + startOffset + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + startOffset + duration);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + startOffset);
      osc.stop(now + startOffset + duration + 0.02);
    }
    window.setTimeout(() => {
      void ctx.close().catch(() => undefined);
    }, 600);
  } catch {
    // Gracefully no-op when audio playback is restricted.
  }
}

function formatReceiptTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "-";
  return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

function receiptBadgeClass(state: string, light: boolean): string {
  const s = state.toLowerCase();
  if (s === "confirmed" || s === "settled" || s === "completed") {
    return light
      ? "border-emerald-300 bg-emerald-50 text-emerald-800"
      : "border-emerald-800 bg-emerald-950/70 text-emerald-300";
  }
  if (s === "payment_detected" || s === "detected") {
    return light
      ? "border-teal-300 bg-teal-50 text-teal-800"
      : "border-teal-800 bg-teal-950/70 text-teal-300";
  }
  if (s === "quote_expired" || s === "expired" || s === "underpaid") {
    return light
      ? "border-amber-300 bg-amber-50 text-amber-800"
      : "border-amber-800 bg-amber-950/70 text-amber-300";
  }
  return light
    ? "border-zinc-300 bg-zinc-100 text-zinc-700"
    : "border-zinc-700 bg-zinc-900 text-zinc-400";
}

function settlementLabel(asset: string | null | undefined): string {
  if (asset === "USDC") return "1:1 USDC";
  if (asset === "USDT") return "1:1 USDT";
  return "KAS L1";
}

export function PosCounter({ initialMerchantId }: { initialMerchantId?: string }) {
  const prefilled = (initialMerchantId ?? "").trim();

  // Preferences
  const [soundEnabled, setSoundEnabled] = useState(true);
  const [lightMode, setLightMode] = useState(false);

  // Unlock state
  const [merchantId, setMerchantId] = useState(prefilled);
  const [editingMerchant, setEditingMerchant] = useState(!prefilled);
  const [pin, setPin] = useState("");
  const [unlocking, setUnlocking] = useState(false);
  const [unlockError, setUnlockError] = useState<string | null>(null);
  const [session, setSession] = useState<PosUnlockSession | null>(null);

  // Active keypad state
  const [rawAmount, setRawAmount] = useState("");
  const [selectedCurrency, setSelectedCurrency] = useState<FiatCurrency>("USD");
  const [itemLabel, setItemLabel] = useState("");
  const [selectedAsset, setSelectedAsset] = useState<PaymentLinkSettlementAsset>("KAS");
  const [buyerRefundAddress, setBuyerRefundAddress] = useState("");
  const [creatingCharge, setCreatingCharge] = useState(false);
  const [chargeError, setChargeError] = useState<string | null>(null);
  const [payout409, setPayout409] = useState<Payout409Info | null>(null);

  // Active charge / QR / Confirmation state
  const [activeCharge, setActiveCharge] = useState<PaySessionV2 | null>(null);
  const [activeChargeItem, setActiveChargeItem] = useState<string>("");
  const [activeChargeAsset, setActiveChargeAsset] = useState<PaymentLinkSettlementAsset>("KAS");
  const [refreshingQuote, setRefreshingQuote] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const chimedSessionRef = useRef<string | null>(null);
  // Resolves once the mount-time lock has cleared any stale scoped POS cookie, so a quick unlock cannot race it.
  const mountLockRef = useRef<Promise<void> | null>(null);

  // Today's receipts drawer
  const [receiptsOpen, setReceiptsOpen] = useState(false);
  const [receipts, setReceipts] = useState<PosReceipt[]>([]);
  const [receiptsLoading, setReceiptsLoading] = useState(false);
  const [receiptsError, setReceiptsError] = useState<string | null>(null);
  const [locking, setLocking] = useState(false);

  // Hydrate persisted sound & theme preferences
  useEffect(() => {
    try {
      const savedSound = window.localStorage.getItem(SOUND_STORAGE_KEY);
      if (savedSound === "false") setSoundEnabled(false);
      const savedTheme = window.localStorage.getItem(THEME_STORAGE_KEY);
      if (savedTheme === "light") setLightMode(true);
    } catch {
      // Ignore storage errors
    }
  }, []);

  const toggleSound = useCallback(() => {
    setSoundEnabled((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(SOUND_STORAGE_KEY, String(next));
      } catch {
        // Ignore storage errors
      }
      return next;
    });
  }, []);

  const toggleTheme = useCallback(() => {
    setLightMode((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(THEME_STORAGE_KEY, next ? "light" : "dark");
      } catch {
        // Ignore storage errors
      }
      return next;
    });
  }, []);

  // A reload on a shared counter tablet always starts locked: drop any still-live scoped POS cookie.
  useEffect(() => {
    mountLockRef.current = fetch("/api/pos/lock", {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
    })
      .then(() => undefined)
      .catch(() => undefined);
  }, []);

  const returnToLocked = useCallback((message?: string) => {
    setSession(null);
    setActiveCharge(null);
    setReceiptsOpen(false);
    setPin("");
    setChargeError(null);
    setPayout409(null);
    if (message) setUnlockError(message);
  }, []);

  // Unlock handler
  const handleUnlock = useCallback(async () => {
    setUnlockError(null);
    const trimmedMerchant = merchantId.trim();
    if (!isValidPosMerchantId(trimmedMerchant)) {
      setUnlockError("Enter a valid Merchant ID to unlock this register.");
      setEditingMerchant(true);
      return;
    }
    if (!isValidPosPin(pin)) {
      setUnlockError("Enter a 4 to 8 digit staff PIN.");
      return;
    }
    setUnlocking(true);
    try {
      if (mountLockRef.current) await mountLockRef.current;
      const unlocked = await posApiFetch<PosUnlockSession>("/api/pos/unlock", {
        method: "POST",
        body: { merchant_id: trimmedMerchant, pin },
      });
      setSession(unlocked);
      setSelectedAsset(unlocked.default_settlement_asset ?? "KAS");
      setPin("");
      setUnlockError(null);
      setEditingMerchant(false);
    } catch (err) {
      const httpErr = err as PosHttpError;
      if (httpErr.status === 401) {
        setUnlockError("Incorrect PIN. Please try again.");
        setPin("");
      } else if (httpErr.status === 429) {
        const wait = httpErr.retryAfter
          ? " Try again in " + httpErr.retryAfter + " seconds."
          : " Please wait a moment and try again.";
        setUnlockError("Too many PIN attempts." + wait);
        setPin("");
      } else {
        setUnlockError(httpErr.message || "Could not unlock register.");
      }
      // Always clear the entered PIN after a failed unlock attempt.
      setPin("");
    } finally {
      setUnlocking(false);
    }
  }, [merchantId, pin]);

  // Keyboard support on the PIN screen
  useEffect(() => {
    if (session) return;
    function onKeyDown(e: KeyboardEvent) {
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA")) return;
      if (/^[0-9]$/.test(e.key)) {
        e.preventDefault();
        setPin((prev) => (prev.length < 8 ? prev + e.key : prev));
      } else if (e.key === "Backspace") {
        e.preventDefault();
        setPin((prev) => prev.slice(0, -1));
      } else if (e.key === "Enter" && pin.length >= 4 && !unlocking) {
        e.preventDefault();
        void handleUnlock();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [session, pin, unlocking, handleUnlock]);

  // Lock register handler
  const handleLock = useCallback(async () => {
    setLocking(true);
    try {
      await posApiFetch<{ locked: boolean }>("/api/pos/lock", { method: "POST" });
    } catch {
      // Clear local state regardless
    } finally {
      setLocking(false);
      returnToLocked();
    }
  }, [returnToLocked]);

  // Create charge
  useEffect(() => {
    setSelectedCurrency(readStoredPriceCurrency("USD"));
  }, []);
  const chargeAmount = useMemo(() => {
    if (selectedCurrency === "JPY") {
      const digits = rawAmount.replace(/[^0-9]/g, "").replace(/^0+/, "");
      return digits ? digits : null;
    }
    return keypadToChargeAmount(rawAmount);
  }, [rawAmount, selectedCurrency]);
  const posDisplayAmount = selectedCurrency === "JPY" ? (chargeAmount ?? "") : rawAmount;
  const needsRefundAddress = selectedAsset === "USDC" || selectedAsset === "USDT";

  const createChargeRequest = useCallback(
    async (opts: {
      amount: string;
      asset: PaymentLinkSettlementAsset;
      item: string;
      refundAddress: string;
    }) => {
      const body: Record<string, string> = {
        fiat_amount: opts.amount,
        fiat_currency: selectedCurrency,
        settlement_asset: opts.asset,
      };
      const trimmedItem = opts.item.trim();
      if (trimmedItem) body.item_label = trimmedItem;
      const trimmedRefund = opts.refundAddress.trim();
      if (trimmedRefund) body.buyer_refund_address = trimmedRefund;

      return posApiFetch<PaySessionV2>("/api/pos/charges", {
        method: "POST",
        body,
      });
    },
    [selectedCurrency],
  );

  const handleCharge = useCallback(async () => {
    setChargeError(null);
    setPayout409(null);
    if (!chargeAmount) {
      setChargeError("Enter a sale amount greater than " + formatPosFiat(0, selectedCurrency) + ".");
      return;
    }
    if (needsRefundAddress && !isKaspaPayAddress(buyerRefundAddress.trim())) {
      setChargeError("Enter a valid Kaspa refund address for " + selectedAsset + " charges.");
      return;
    }
    setCreatingCharge(true);
    try {
      const created = await createChargeRequest({
        amount: chargeAmount,
        asset: selectedAsset,
        item: itemLabel,
        refundAddress: needsRefundAddress ? buyerRefundAddress : "",
      });
      chimedSessionRef.current = null;
      setActiveCharge(created);
      setActiveChargeItem(itemLabel.trim());
      setActiveChargeAsset(selectedAsset);
      setNowMs(Date.now());
    } catch (err) {
      const httpErr = err as PosHttpError;
      if (httpErr.status === 401) {
        returnToLocked("Register session expired. Enter your staff PIN to continue.");
        return;
      }
      const p409 = classifyPayout409Error(httpErr);
      if (p409) setPayout409(p409);
      else setChargeError(httpErr.message || "Could not create charge.");
    } finally {
      setCreatingCharge(false);
    }
  }, [
    chargeAmount,
    selectedCurrency,
    needsRefundAddress,
    buyerRefundAddress,
    selectedAsset,
    itemLabel,
    createChargeRequest,
    returnToLocked,
  ]);

  // Countdown tick while a charge is active
  const activeDisplayState: PayDisplayState | null = useMemo(() => {
    if (!activeCharge) return null;
    return resolveDisplayState(activeCharge, nowMs);
  }, [activeCharge, nowMs]);

  useEffect(() => {
    if (!activeCharge || activeDisplayState === "confirmed") return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [activeCharge, activeDisplayState]);

  // Poll active charge: fast (2.5s) while active, slow (12s) while quote_expired
  const activeSessionId = activeCharge?.session_id ?? null;
  useEffect(() => {
    if (!activeSessionId || !session) return;
    if (
      activeDisplayState === "confirmed" ||
      activeDisplayState === "failed" ||
      activeDisplayState === "refunded"
    ) {
      return;
    }
    const intervalMs = activeDisplayState === "quote_expired" ? 12_000 : 2_500;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void posApiFetch<PaySessionV2>(
        "/api/pos/charges/" + encodeURIComponent(activeSessionId),
      )
        .then((next) => {
          if (cancelled) return;
          setActiveCharge((prev) => mergeSession(prev, next));
          setNowMs(Date.now());
        })
        .catch((err) => {
          if (cancelled) return;
          const httpErr = err as PosHttpError;
          if (httpErr.status === 401) {
            returnToLocked("Register session expired. Enter your staff PIN to continue.");
          }
        });
    }, intervalMs);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [activeSessionId, session, activeDisplayState, returnToLocked]);

  // Play chime once when a charge reaches confirmed
  useEffect(() => {
    if (
      activeDisplayState === "confirmed" &&
      activeSessionId &&
      chimedSessionRef.current !== activeSessionId
    ) {
      chimedSessionRef.current = activeSessionId;
      if (soundEnabled) playConfirmationChime();
    }
  }, [activeDisplayState, activeSessionId, soundEnabled]);

  // Refresh quote: only offered once the quote has expired. Never creates a new POS charge silently;
  // if the refresh fails (e.g. 409 on an expired stablecoin quote) staff see an error and can choose "New charge".
  const handleRefreshQuote = useCallback(async () => {
    if (!activeCharge?.session_id) return;
    if (!shouldShowPosRefreshQuote(activeDisplayState)) return;
    setRefreshingQuote(true);
    setChargeError(null);
    try {
      const refreshed = await posApiFetch<PaySessionV2>(
        "/api/pay/sessions/" + encodeURIComponent(activeCharge.session_id) + "/refresh",
        { method: "POST" },
      );
      setActiveCharge((prev) => mergeSession(prev, refreshed));
      setNowMs(Date.now());
    } catch (err) {
      const httpErr = err as PosHttpError;
      if (httpErr.status === 401) {
        returnToLocked("Register session expired. Enter your staff PIN to continue.");
        return;
      }
      setChargeError(
        (httpErr.message || "Could not refresh quote.") +
          ' Tap "New charge" to start a fresh charge for this sale.',
      );
    } finally {
      setRefreshingQuote(false);
    }
  }, [activeCharge, activeDisplayState, returnToLocked]);

  const handleNextSale = useCallback(() => {
    setActiveCharge(null);
    setRawAmount("");
    setItemLabel("");
    setChargeError(null);
    setPayout409(null);
  }, []);

  // Load today's receipts
  const loadReceipts = useCallback(async () => {
    setReceiptsLoading(true);
    setReceiptsError(null);
    try {
      const data = await posApiFetch<{ receipts?: PosReceipt[] }>("/api/pos/receipts/today");
      setReceipts(Array.isArray(data?.receipts) ? data.receipts : []);
    } catch (err) {
      const httpErr = err as PosHttpError;
      if (httpErr.status === 401) {
        returnToLocked("Register session expired. Enter your staff PIN to continue.");
        return;
      }
      setReceiptsError(httpErr.message || "Could not load today's receipts.");
    } finally {
      setReceiptsLoading(false);
    }
  }, [returnToLocked]);

  const openReceipts = useCallback(() => {
    setReceiptsOpen(true);
    void loadReceipts();
  }, [loadReceipts]);

  // Derived QR URI & countdown for active charge
  const paymentView = useMemo(() => posPaymentView(activeCharge), [activeCharge]);
  const showSingleQr = paymentView.showSingleQr;
  const outputEntries = paymentView.outputs;
  const isMultiOutput = outputEntries.length > 1;
  const isUnderpaidRemaining =
    activeDisplayState === "underpaid" && parseSompiSafe(activeCharge?.underpaid_sompi) !== null;
  const requiredSompi = useMemo(
    () => effectivePosQrSompi(activeCharge, activeDisplayState),
    [activeCharge, activeDisplayState],
  );

  const kaspaUri = useMemo(() => {
    if (!activeCharge) return null;
    if (!showSingleQr) return null;
    const addr =
      activeCharge.deposit_address ??
      activeCharge.stablecoin_settlement?.deposit_address ??
      activeCharge.stablecoin_settlement?.outputs?.[0]?.address;
    if (!addr || requiredSompi === null) return null;
    try {
      return buildCanonicalKaspaUri({
        address: addr,
        amountSompi: requiredSompi,
        memo: activeChargeItem || undefined,
      });
    } catch {
      return null;
    }
  }, [activeCharge, requiredSompi, showSingleQr, activeChargeItem]);

  const countdownSeconds = useMemo(() => {
    const exp = sessionCountdownExpiry(activeCharge);
    if (!exp) return null;
    const ms = Date.parse(exp);
    if (!Number.isFinite(ms)) return null;
    return Math.max(0, Math.floor((ms - nowMs) / 1000));
  }, [activeCharge, nowMs]);

  const confirmedTodayTotal = useMemo(() => {
    return sumConfirmedReceiptCents(receipts);
  }, [receipts]);

  // Theme surfaces
  const shellClass = lightMode
    ? "bg-zinc-50 text-zinc-900"
    : "bg-[#0b1112] text-zinc-100";
  const surfaceClass = lightMode
    ? "border-zinc-200 bg-white text-zinc-900 shadow-sm"
    : "border-[#72b9a8]/20 bg-[#111a1b] text-zinc-100";
  const mutedTextClass = lightMode ? "text-zinc-600" : "text-zinc-400";
  const keypadBtnClass = lightMode
    ? "border-zinc-200 bg-zinc-50 text-zinc-900 hover:bg-zinc-100 active:bg-zinc-200"
    : "border-zinc-800 bg-zinc-950/80 text-zinc-100 hover:border-zinc-700 hover:bg-zinc-900 active:bg-zinc-800";
  const inputThemeClass = lightMode
    ? "w-full rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm text-zinc-900 placeholder:text-zinc-400 focus:border-teal-600 focus:outline-none focus:ring-1 focus:ring-teal-600"
    : "input";

  return (
    <div
      className={"fixed inset-0 z-40 flex flex-col overflow-y-auto " + shellClass}
      data-testid="pos-root"
      data-pos-theme={lightMode ? "light" : "dark"}
    >
      {/* Compact Countertop Header */}
      <header
        className={
          "sticky top-0 z-20 flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3 " +
          (lightMode
            ? "border-zinc-200 bg-white/95 backdrop-blur"
            : "border-zinc-800/80 bg-[#0b1112]/95 backdrop-blur")
        }
      >
        <div className="flex min-w-0 items-center gap-2.5">
          <KasGateMark className="h-6 w-auto flex-none" />
          <KaspaLogo className="h-5 w-5 flex-none" />
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold">
              {session ? session.merchant_name : "KasGate POS"}
            </p>
            {session ? (
              <p className={"truncate text-xs " + mutedTextClass} data-testid="pos-pin-label">
                {session.pin_label} · Counter Mode
              </p>
            ) : (
              <p className={"truncate text-xs " + mutedTextClass}>Countertop Register</p>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5 sm:gap-2">
          <button
            type="button"
            onClick={toggleSound}
            aria-label={soundEnabled ? "Mute confirmation chime" : "Enable confirmation chime"}
            title={soundEnabled ? "Sound chime on" : "Sound chime muted"}
            className={
              "inline-flex min-h-[40px] items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition " +
              keypadBtnClass
            }
            data-testid="pos-sound-toggle"
          >
            {soundEnabled ? (
              <Volume2 className="h-4 w-4 text-teal-500" aria-hidden />
            ) : (
              <VolumeX className="h-4 w-4" aria-hidden />
            )}
            <span className="hidden sm:inline">{soundEnabled ? "Sound On" : "Muted"}</span>
          </button>

          <button
            type="button"
            onClick={toggleTheme}
            aria-label={lightMode ? "Switch to dark theme" : "Switch to light theme"}
            className={
              "inline-flex min-h-[40px] items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition " +
              keypadBtnClass
            }
            data-testid="pos-theme-toggle"
          >
            {lightMode ? (
              <Moon className="h-4 w-4" aria-hidden />
            ) : (
              <Sun className="h-4 w-4 text-amber-300" aria-hidden />
            )}
            <span className="hidden sm:inline">{lightMode ? "Dark" : "Light"}</span>
          </button>

          {session ? (
            <>
              <button
                type="button"
                onClick={openReceipts}
                className={
                  "inline-flex min-h-[40px] items-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition " +
                  keypadBtnClass
                }
                data-testid="pos-receipts-btn"
              >
                <Receipt className="h-4 w-4 text-teal-500" aria-hidden />
                <span>Receipts</span>
              </button>

              <button
                type="button"
                onClick={() => void handleLock()}
                disabled={locking}
                className="btn-danger min-h-[40px] px-3 py-1.5 text-xs"
                data-testid="pos-lock-btn"
              >
                <Lock className="h-3.5 w-3.5" aria-hidden />
                <span>{locking ? "Locking…" : "Lock"}</span>
              </button>
            </>
          ) : null}
        </div>
      </header>

      {/* Main Countertop Body */}
      <div className="mx-auto flex w-full max-w-2xl flex-1 flex-col justify-center px-4 py-6 sm:py-8">
        {/* SCREEN 1: Staff PIN Unlock */}
        {!session ? (
          <div
            className={"mx-auto w-full max-w-sm rounded-2xl border p-5 sm:p-6 " + surfaceClass}
            data-testid="pos-unlock-screen"
          >
            <div className="text-center">
              <h1 className="text-xl font-semibold">Unlock Register</h1>
              <p className={"mt-1 text-sm " + mutedTextClass}>
                Enter your 4 to 8 digit staff PIN to start ringing up sales.
              </p>
            </div>

            {/* Merchant ID (prefilled from ?merchant=... or editable) */}
            <div className="mt-4">
              {editingMerchant ? (
                <div>
                  <label htmlFor="pos-merchant-id" className="label">
                    Merchant ID
                  </label>
                  <input
                    id="pos-merchant-id"
                    type="text"
                    value={merchantId}
                    onChange={(e) => setMerchantId(e.target.value)}
                    placeholder="Merchant ID"
                    className={inputThemeClass}
                    data-testid="pos-merchant-input"
                  />
                </div>
              ) : (
                <div
                  className={
                    "flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs " +
                    (lightMode ? "border-zinc-200 bg-zinc-50" : "border-zinc-800 bg-zinc-950/60")
                  }
                >
                  <span className="truncate">
                    <span className={mutedTextClass}>Merchant: </span>
                    <strong className="font-mono" data-testid="pos-merchant-prefilled">
                      {merchantId}
                    </strong>
                  </span>
                  <button
                    type="button"
                    className="text-teal-500 hover:underline"
                    onClick={() => setEditingMerchant(true)}
                  >
                    Change
                  </button>
                </div>
              )}
            </div>

            {/* Masked PIN Dots */}
            <div
              className="mt-5 flex items-center justify-center gap-2.5 py-2"
              aria-label={"PIN entered: " + pin.length + " digits"}
              data-testid="pos-pin-dots"
            >
              {Array.from({ length: Math.max(4, Math.min(8, pin.length || 4)) }).map((_, idx) => {
                const filled = idx < pin.length;
                return (
                  <span
                    key={idx}
                    className={
                      "h-3.5 w-3.5 rounded-full border transition " +
                      (filled
                        ? "border-teal-400 bg-teal-400 scale-110"
                        : lightMode
                          ? "border-zinc-300 bg-transparent"
                          : "border-zinc-700 bg-transparent")
                    }
                  />
                );
              })}
            </div>

            {unlockError ? (
              <div className="mt-3" data-testid="pos-unlock-error">
                <ErrorBanner message={unlockError} />
              </div>
            ) : null}

            {/* Numeric PIN Keypad */}
            <div className="mt-4 grid grid-cols-3 gap-2.5" data-testid="pos-pin-keypad">
              {["1", "2", "3", "4", "5", "6", "7", "8", "9"].map((digit) => (
                <button
                  key={digit}
                  type="button"
                  onClick={() => setPin((prev) => (prev.length < 8 ? prev + digit : prev))}
                  className={
                    "min-h-[56px] rounded-xl border text-xl font-semibold transition " +
                    keypadBtnClass
                  }
                  data-testid={"pos-pin-key-" + digit}
                >
                  {digit}
                </button>
              ))}
              <button
                type="button"
                onClick={() => setPin("")}
                className={
                  "min-h-[56px] rounded-xl border text-xs font-semibold uppercase tracking-wide transition " +
                  keypadBtnClass
                }
                data-testid="pos-pin-key-clear"
              >
                Clear
              </button>
              <button
                type="button"
                onClick={() => setPin((prev) => (prev.length < 8 ? prev + "0" : prev))}
                className={
                  "min-h-[56px] rounded-xl border text-xl font-semibold transition " +
                  keypadBtnClass
                }
                data-testid="pos-pin-key-0"
              >
                0
              </button>
              <button
                type="button"
                onClick={() => setPin((prev) => prev.slice(0, -1))}
                aria-label="Backspace"
                className={
                  "flex min-h-[56px] items-center justify-center rounded-xl border transition " +
                  keypadBtnClass
                }
                data-testid="pos-pin-key-backspace"
              >
                <Delete className="h-5 w-5" aria-hidden />
              </button>
            </div>

            <button
              type="button"
              disabled={unlocking || pin.length < 4}
              onClick={() => void handleUnlock()}
              className="btn-primary mt-4 min-h-[52px] w-full text-base font-semibold"
              data-testid="pos-unlock-submit"
            >
              {unlocking ? "Unlocking…" : "Unlock Register"}
            </button>
            <p className={"mt-4 text-center text-xs leading-relaxed " + mutedTextClass} data-testid="pos-unlock-help">
              New to KasGate POS? Create your Merchant ID and staff PIN in the{" "}
              <Link href="/dashboard#dash-pay" className="whitespace-nowrap underline underline-offset-2 hover:opacity-80">
                Merchant Dashboard
              </Link>{" "}
              ·{" "}
              <Link href="/docs/pay#pos-setup" className="whitespace-nowrap underline underline-offset-2 hover:opacity-80">
                How POS works
              </Link>
            </p>
          </div>
        ) : activeCharge && activeDisplayState === "confirmed" ? (
          /* SCREEN 3: Full-Screen Instant Confirmation */
          <div
            className={
              "mx-auto flex w-full max-w-md flex-col items-center rounded-2xl border p-8 text-center " +
              surfaceClass
            }
            data-testid="pos-confirmed-screen"
          >
            <div className="relative flex h-24 w-24 items-center justify-center">
              <span
                className="pos-confirm-ring absolute inset-0 rounded-full bg-emerald-400/35"
                aria-hidden
              />
              <span className="pos-confirm-pop relative flex h-20 w-20 items-center justify-center rounded-full bg-emerald-500 text-white shadow-lg shadow-emerald-500/30">
                <Check className="h-11 w-11 stroke-[3]" aria-hidden />
              </span>
            </div>

            <p className="mt-6 text-sm font-semibold uppercase tracking-widest text-emerald-500">
              Payment Confirmed
            </p>
            <p className="mt-2 text-5xl font-bold tracking-tight sm:text-6xl" data-testid="pos-confirmed-amount">
              {formatFiatDisplay(activeCharge.fiat_amount ?? activeCharge.amount_usd, activeCharge.fiat_currency ?? selectedCurrency)}
            </p>
            <p className={"mt-1.5 text-sm " + mutedTextClass}>
              Settled via {settlementLabel(activeCharge.settlement_asset ?? activeChargeAsset)}
            </p>
            {activeChargeItem ? (
              <p className="mt-2 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-3 py-1 text-xs font-medium text-emerald-400">
                {activeChargeItem}
              </p>
            ) : null}

            {(activeCharge.txid || activeCharge.kas_tx_id) ? (
              <div className="mt-4 space-y-2">
                <p className={"font-mono text-xs " + mutedTextClass} data-testid="pos-confirmed-txid">
                  Tx: {shortTxHash(String(activeCharge.txid ?? activeCharge.kas_tx_id))}
                </p>
                {sessionSignedReceiptHref(activeCharge) ? (
                  <a
                    href={GATEWAY_PUBLIC_URL + sessionSignedReceiptHref(activeCharge)}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1.5 text-xs font-medium text-teal-500 underline-offset-2 hover:underline"
                    data-testid="pos-confirmed-receipt-link"
                  >
                    View signed receipt
                  </a>
                ) : null}
              </div>
            ) : null}

            <button
              type="button"
              onClick={handleNextSale}
              className="btn-primary mt-8 min-h-[54px] w-full text-base font-semibold"
              data-testid="pos-next-sale-btn"
            >
              Next Sale
            </button>
          </div>
        ) : activeCharge ? (
          /* SCREEN 2: Customer-Facing High-Contrast QR */
          <div
            className={
              "mx-auto flex w-full max-w-md flex-col items-center rounded-2xl border p-5 text-center sm:p-7 " +
              surfaceClass
            }
            data-testid="pos-qr-screen"
          >
            <div className="w-full">
              <p className={"text-sm font-semibold " + (lightMode ? "text-zinc-700" : "text-zinc-200")} data-testid="pos-scan-prompt">
                Scan with your Kaspa wallet to pay
              </p>
              <p className={"mt-0.5 text-xs font-medium uppercase tracking-widest " + mutedTextClass}>
                {settlementLabel(activeCharge.settlement_asset ?? activeChargeAsset)}
              </p>
              {(() => {
                const posDisplay = formatFiatAndKas({
                  fiatAmount: activeCharge.fiat_amount ?? activeCharge.amount_usd,
                  fiatCurrency: activeCharge.fiat_currency ?? selectedCurrency,
                  sompi: requiredSompi,
                });
                return (
                  <>
                    <p className="mt-2 text-5xl font-bold tracking-tight sm:text-6xl" data-testid="pos-qr-fiat">
                      {posDisplay.fiat}
                    </p>
                    {posDisplay.kas ? (
                      <p
                        className={"mt-1 font-mono text-sm font-medium " + mutedTextClass}
                        data-testid="pos-qr-kas"
                      >
                        {posDisplay.kas}
                        {isUnderpaidRemaining ? " remaining" : ""}
                      </p>
                    ) : null}
                  </>
                );
              })()}
              {activeChargeItem ? (
                <p className={"mt-1 text-sm " + mutedTextClass}>{activeChargeItem}</p>
              ) : null}
            </div>

            {/* Crisp solid white quiet-zone card in both light & dark modes (single-output charges only) */}
            {showSingleQr ? (
            <div
              className="mt-5 flex items-center justify-center rounded-2xl border border-zinc-200 bg-white p-4 shadow-sm sm:p-5"
              data-testid="pos-qr-card"
            >
              {kaspaUri ? (
                <QrCode
                  value={kaspaUri}
                  size={240}
                  label="Kaspa payment QR code"
                  testId="pos-payment-qr"
                />
              ) : (
                <div className="flex h-[240px] w-[240px] items-center justify-center text-sm text-zinc-500">
                  Quote unavailable
                </div>
              )}
            </div>
            ) : null}

            {kaspaUri ? (
              <p className="sr-only" data-testid="pos-qr-uri">
                {kaspaUri}
              </p>
            ) : null}

            {/* Status & Calm Countdown */}
            <div className="mt-4 flex flex-wrap items-center justify-center gap-2 text-xs">
              <span
                className={
                  "badge " +
                  receiptBadgeClass(activeDisplayState ?? "ready_to_pay", lightMode)
                }
                data-testid="pos-charge-status"
              >
                {activeDisplayState === "payment_detected"
                  ? "Payment detected · confirming"
                  : activeDisplayState === "quote_expired"
                    ? "Quote expired"
                    : activeDisplayState === "underpaid"
                      ? "Partial payment received"
                      : "Waiting for payment"}
              </span>
              {countdownSeconds !== null && activeDisplayState !== "quote_expired" ? (
                <span className={"font-mono " + mutedTextClass} data-testid="pos-qr-countdown">
                  Rate locked · {formatCountdown(countdownSeconds)}
                </span>
              ) : null}
            </div>

            {/* 2-output stablecoin charges: list each output's address + exact KAS with copy buttons */}
            {isMultiOutput ? (
              <div
                className={
                  "mt-4 w-full rounded-xl border p-3 text-left text-xs " +
                  (lightMode ? "border-zinc-200 bg-zinc-50" : "border-zinc-800 bg-zinc-950/60")
                }
                data-testid="pos-multi-output"
              >
                <p className="font-semibold">Send these two Kaspa payments together</p>
                <p className={"mt-1 " + mutedTextClass}>
                  Pay both amounts in one wallet transaction. Output 1 is the {activeChargeAsset} swap
                  deposit. Output 2 is the KasGate service fee.
                </p>
                <ol className="mt-2 space-y-2.5">
                  {outputEntries.map((out) => (
                    <li
                      key={out.role + "-" + out.index}
                      className={
                        "rounded-lg border p-2.5 " +
                        (lightMode ? "border-zinc-200 bg-white" : "border-zinc-800 bg-zinc-900/60")
                      }
                      data-testid={"pos-output-" + out.index}
                    >
                      <p className="font-medium uppercase tracking-wide">
                        Output {out.index}: {out.label}
                      </p>
                      <p
                        className="mt-1.5 break-all font-mono"
                        data-testid={"pos-output-" + out.index + "-address"}
                      >
                        {out.address}
                      </p>
                      <p
                        className="mt-1 font-mono text-sm font-medium"
                        data-testid={"pos-output-" + out.index + "-amount"}
                      >
                        {out.amountKas ? out.amountKas + " KAS" : "-"}
                      </p>
                      <div className="mt-2 flex flex-wrap gap-2">
                        <CopyButton
                          value={out.address}
                          label={"Copy output " + out.index + " address"}
                        />
                        {out.amountKas ? (
                          <CopyButton
                            value={out.amountKas}
                            label={"Copy output " + out.index + " amount"}
                          />
                        ) : null}
                      </div>
                    </li>
                  ))}
                </ol>
              </div>
            ) : null}

            {chargeError || payout409 ? (
              <div className="mt-3 w-full space-y-2">
                <PayoutRequiredBanner info={payout409} />
                {chargeError ? <ErrorBanner message={chargeError} /> : null}
              </div>
            ) : null}

            <div
              className={
                "mt-5 grid w-full gap-2.5 " +
                (shouldShowPosRefreshQuote(activeDisplayState) ? "grid-cols-2" : "grid-cols-1")
              }
            >
              {shouldShowPosRefreshQuote(activeDisplayState) ? (
                <button
                  type="button"
                  onClick={() => void handleRefreshQuote()}
                  disabled={refreshingQuote}
                  className={
                    "inline-flex min-h-[48px] items-center justify-center gap-1.5 rounded-xl border px-3 text-sm font-medium transition " +
                    keypadBtnClass
                  }
                  data-testid="pos-refresh-quote-btn"
                >
                  <RefreshCw
                    className={"h-4 w-4 " + (refreshingQuote ? "animate-spin" : "")}
                    aria-hidden
                  />
                  {refreshingQuote ? "Refreshing…" : "Refresh Quote"}
                </button>
              ) : null}
              <button
                type="button"
                onClick={handleNextSale}
                className="btn-danger min-h-[48px] rounded-xl text-sm"
                data-testid="pos-cancel-charge-btn"
              >
                {activeDisplayState === "quote_expired" ? "New charge" : "Cancel / New"}
              </button>
            </div>

            {kaspaUri && showSingleQr ? (
              <>
                <ExchangePaySteps className="mt-3">
                  <div className="flex min-w-0 flex-wrap gap-2">
                    <CopyButton value={kaspaUri.split("?")[0]!} label="Copy address" />
                    {requiredSompi !== null ? (
                      <CopyButton value={sompiToKasDecimal(requiredSompi)} label="Copy KAS amount" />
                    ) : null}
                  </div>
                </ExchangePaySteps>
                <div className="mt-3">
                  <CopyButton value={kaspaUri} label="Copy payment URI" />
                </div>
              </>
            ) : null}
          </div>
        ) : (
          /* SCREEN 2A: Active Countertop Keypad */
          <div
            className={"mx-auto w-full max-w-md rounded-2xl border p-5 sm:p-6 " + surfaceClass}
            data-testid="pos-keypad-screen"
          >
            {/* Large Primary Fiat Display */}
            <div
              className={
                "rounded-xl border px-4 py-4 text-right " +
                (lightMode ? "border-zinc-200 bg-zinc-50" : "border-zinc-800 bg-zinc-950/70")
              }
            >
              <p className={"text-xs uppercase tracking-wide " + mutedTextClass}>Sale Total ({selectedCurrency})</p>
              <p
                className={
                  "mt-1 break-words font-mono font-bold tracking-tight sm:text-4xl " +
                  (formatPosFiat(posDisplayAmount, selectedCurrency).length > 12 ? "text-xl" : "text-2xl")
                }
                data-testid="pos-amount-display"
              >
                {formatPosFiat(posDisplayAmount, selectedCurrency)}
              </p>
            </div>

            {/* Quick-Tap Presets */}
            <div className="mt-3 grid grid-cols-4 gap-2" data-testid="pos-presets">
              {POS_PRESET_AMOUNTS.map((preset) => {
                const shortLabel = formatPosFiat(preset, selectedCurrency);
                return (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => {
                      setChargeError(null);
                      setRawAmount(selectedCurrency === "JPY" ? String(Number(preset)) : applyKeypadPreset(preset));
                    }}
                    className={
                      "min-h-[44px] rounded-xl border px-0.5 py-1 text-xs font-semibold leading-tight transition " +
                      keypadBtnClass
                    }
                    data-testid={"pos-preset-" + Number(preset).toFixed(0)}
                  >
                    {shortLabel}
                  </button>
                );
              })}
            </div>

            {/* Optional Item Note & Settlement Asset Selector */}
            <div className="mt-3 space-y-2.5">
              <input
                type="text"
                maxLength={120}
                value={itemLabel}
                onChange={(e) => setItemLabel(e.target.value)}
                placeholder="Optional item note (e.g. Iced Latte)"
                className={inputThemeClass}
                data-testid="pos-item-input"
              />

              <div className="flex items-center gap-2">
                <label htmlFor="pos-currency-select" className="text-xs font-medium text-zinc-400">
                  Currency
                </label>
                <select
                  id="pos-currency-select"
                  className={inputThemeClass + " flex-1 text-xs"}
                  value={selectedCurrency}
                  onChange={(e) => {
                    const next = e.target.value as FiatCurrency;
                    setSelectedCurrency(next);
                    if (next === "JPY" && rawAmount.includes(".")) setRawAmount(rawAmount.split(".")[0] ?? "");
                    setChargeError(null);
                  }}
                  data-testid="pos-currency-select"
                >
                  {FIAT_CURRENCY_OPTIONS.map((c) => (
                    <option key={c.code} value={c.code}>
                      {c.code} ({c.name})
                    </option>
                  ))}
                </select>
              </div>

              {session.supported_assets.length > 1 ? (
                <div className="flex flex-wrap items-center gap-1.5" data-testid="pos-asset-picker">
                  {session.supported_assets.map((asset) => {
                    const active = selectedAsset === asset;
                    return (
                      <button
                        key={asset}
                        type="button"
                        onClick={() => {
                          setSelectedAsset(asset);
                          setChargeError(null);
                        }}
                        className={
                          "min-h-[36px] flex-1 rounded-lg border px-2.5 text-xs font-semibold transition " +
                          (active
                            ? "border-teal-400 bg-teal-500/20 text-teal-400"
                            : keypadBtnClass)
                        }
                        data-testid={"pos-asset-" + asset}
                      >
                        {asset}
                      </button>
                    );
                  })}
                </div>
              ) : null}

              {needsRefundAddress ? (
                <div>
                  <label htmlFor="pos-refund-addr" className="label">
                    Customer Kaspa refund address (required for {selectedAsset})
                  </label>
                  <input
                    id="pos-refund-addr"
                    type="text"
                    value={buyerRefundAddress}
                    onChange={(e) => setBuyerRefundAddress(e.target.value)}
                    placeholder="kaspa:qq..."
                    className={inputThemeClass + " font-mono text-xs"}
                    data-testid="pos-refund-input"
                  />
                </div>
              ) : null}
            </div>

            {chargeError || payout409 ? (
              <div className="mt-3 space-y-2" data-testid="pos-charge-error">
                <PayoutRequiredBanner info={payout409} />
                {chargeError ? <ErrorBanner message={chargeError} /> : null}
              </div>
            ) : null}

            {/* Countertop Numeric Keypad */}
            <div className="mt-4 grid grid-cols-3 gap-2.5" data-testid="pos-amount-keypad">
              {["1", "2", "3", "4", "5", "6", "7", "8", "9", ".", "0"].map((key) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => {
                    setChargeError(null);
                    setRawAmount((prev) => applyKeypadKey(prev, key));
                  }}
                  className={
                    "min-h-[58px] rounded-xl border text-xl font-semibold transition " +
                    keypadBtnClass
                  }
                  data-testid={"pos-key-" + (key === "." ? "dot" : key)}
                >
                  {key}
                </button>
              ))}
              <button
                type="button"
                onClick={() => {
                  setChargeError(null);
                  setRawAmount((prev) => applyKeypadKey(prev, "backspace"));
                }}
                aria-label="Backspace"
                className={
                  "flex min-h-[58px] items-center justify-center rounded-xl border transition " +
                  keypadBtnClass
                }
                data-testid="pos-key-backspace"
              >
                <Delete className="h-5 w-5" aria-hidden />
              </button>
            </div>

            <div className="mt-3 flex gap-2.5">
              <button
                type="button"
                onClick={() => {
                  setChargeError(null);
                  setRawAmount("");
                }}
                className={
                  "min-h-[54px] rounded-xl border px-4 text-sm font-semibold transition " +
                  keypadBtnClass
                }
                data-testid="pos-key-clear"
              >
                Clear
              </button>
              <button
                type="button"
                disabled={creatingCharge || !chargeAmount}
                onClick={() => void handleCharge()}
                className="btn-primary min-h-[54px] flex-1 rounded-xl text-base font-semibold"
                data-testid="pos-charge-btn"
              >
                {creatingCharge
                  ? "Creating Quote…"
                  : chargeAmount
                    ? "Charge " + formatFiatDisplay(chargeAmount, selectedCurrency)
                    : "Enter Amount"}
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Today's Register Receipts Drawer */}
      {receiptsOpen ? (
        <div
          className="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-xs"
          role="dialog"
          aria-modal="true"
          aria-label="Today's Register Receipts"
          data-testid="pos-receipts-drawer"
        >
          <div
            className={
              "flex h-full w-full max-w-md flex-col border-l p-5 shadow-2xl " + surfaceClass
            }
          >
            <div className="flex items-center justify-between gap-2 border-b border-zinc-800/40 pb-3">
              <div>
                <h2 className="text-base font-semibold">Today&apos;s Register Receipts</h2>
                <p className={"text-xs " + mutedTextClass}>
                  Read only · {receipts.length} {receipts.length === 1 ? "sale" : "sales"} ·{" "}
                  {formatCentsUsd(confirmedTodayTotal)} confirmed
                </p>
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => void loadReceipts()}
                  disabled={receiptsLoading}
                  aria-label="Refresh receipts"
                  className={
                    "inline-flex min-h-[38px] items-center justify-center rounded-lg border px-2.5 " +
                    keypadBtnClass
                  }
                  data-testid="pos-receipts-refresh"
                >
                  <RefreshCw
                    className={"h-4 w-4 " + (receiptsLoading ? "animate-spin" : "")}
                    aria-hidden
                  />
                </button>
                <button
                  type="button"
                  onClick={() => setReceiptsOpen(false)}
                  aria-label="Close receipts"
                  className={
                    "inline-flex min-h-[38px] items-center justify-center rounded-lg border px-2.5 " +
                    keypadBtnClass
                  }
                  data-testid="pos-receipts-close"
                >
                  <X className="h-4 w-4" aria-hidden />
                </button>
              </div>
            </div>

            <div className="mt-4 flex-1 overflow-y-auto">
              {receiptsError ? <ErrorBanner message={receiptsError} /> : null}
              {receiptsLoading ? (
                <div className="flex items-center gap-2 py-6 text-sm text-zinc-400">
                  <Spinner />
                  <span>Loading today&apos;s receipts…</span>
                </div>
              ) : receipts.length === 0 ? (
                <p className={"py-10 text-center text-sm " + mutedTextClass}>
                  No register receipts recorded today yet.
                </p>
              ) : (
                <ul className="space-y-2.5">
                  {receipts.map((item) => (
                    <li
                      key={item.session_id}
                      className={
                        "rounded-xl border p-3.5 text-sm " +
                        (lightMode
                          ? "border-zinc-200 bg-zinc-50"
                          : "border-zinc-800 bg-zinc-950/70")
                      }
                      data-testid={"pos-receipt-" + item.session_id}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <p className="font-semibold">
                            {formatFiatDisplay(item.amount_usd, item.fiat_currency || "USD")}
                          </p>
                          <p className={"truncate text-xs " + mutedTextClass}>
                            {item.item_label || "Counter sale"} ·{" "}
                            {formatReceiptTime(item.confirmed_at ?? item.created_at)}
                          </p>
                        </div>
                        <span className={"badge " + receiptBadgeClass(item.display_state, lightMode)}>
                          {item.display_state.replace(/_/g, " ")}
                        </span>
                      </div>
                      <div
                        className={
                          "mt-2 flex flex-wrap items-center justify-between gap-2 text-xs " +
                          mutedTextClass
                        }
                      >
                        <span>{settlementLabel(item.settlement_asset)}</span>
                        <span className="font-mono">{shortTxHash(item.kaspa_tx_hash)}</span>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
