"use client";

import Link from "next/link";
import { AlertTriangle, CheckCircle2, ChevronDown, Clock, ExternalLink, RefreshCw, ShieldCheck, Wallet } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { IS_TESTNET, KASPA_NETWORK, TESTNET_FAUCET_URL } from "@/lib/config";
import { formatFiatAndKas } from "@/lib/fiat-currency";
import { isKaspaPayAddress } from "@/lib/kasgate-pay";
import { buildKaspaQrUri, optionalQrMessage } from "@/lib/kaspa-qr";
import {
  detectInjectedWallets,
  payWithWalletTarget,
  sompiToKasDecimal,
  WALLET_TARGETS,
  type WalletTargetId,
} from "@/lib/kaspa-uri";
import {
  classifyLinkSessionConflict,
  formatCountdown,
  formatFiatDisplay,
  mergeSession,
  parseSompiSafe,
  resolveDisplayState,
  sessionCountdownExpiry,
  sessionRequiredSompi,
  sessionSignedReceiptHref,
  type PayDisplayState,
  type PaySessionV2,
  type PublicPaymentLink,
} from "@/lib/pay-links";
import {
  buildBuyKasWithCardHref,
  openExternalWithFallback,
  BUY_KAS_WITH_CARD_NOTE,
  isOnrampEligible,
  isSafeHttpsUrl,
  ONRAMP_DISCLOSURE,
  parseOnrampResponse,
} from "@/lib/pay-phase-c";
import { GATEWAY_PUBLIC_URL } from "@/lib/config";
import {
  fromPaySession,
  isValidPaySessionId,
  normalizeBuyerTaxReceipt,
  type BuyerTaxReceipt as BuyerTaxReceiptData,
} from "@/lib/buyer-receipt";
import { BuyerTaxReceipt } from "./buyer-tax-receipt";
import { CopyButton } from "./copy-button";
import { KasGateMark } from "./kasgate-mark";
import { KaspaLogo } from "./kaspa-logo";
import { PoweredByKaspa } from "./powered-by-kaspa";
import { getWalletAdapter, type WalletId } from "@/lib/wallets";
import { KaspaQrCard } from "./kaspa-qr-card";
import { KusdtCheckoutPanel } from "./kusdt-checkout-panel";
import { KUSDT_TN10_ENABLED, isKusdtCheckout, kusdtPaymentDetails } from "@/lib/kusdt-checkout";
import { QrCode } from "./qr-code";
import { WalletConnectorModal } from "./wallet-connector-modal";
import { ErrorBanner, Spinner } from "./ui";

const STEP_ORDER: readonly { key: "ready_to_pay" | "payment_detected" | "confirmed"; label: string }[] = [
  { key: "ready_to_pay", label: "Ready to pay" },
  { key: "payment_detected", label: "Payment detected" },
  { key: "confirmed", label: "Confirmed" },
];

/** True when the session carries any stablecoin settlement block (single- or multi-output). */
function isStablecoinCheckoutFor(session: PaySessionV2 | null): boolean {
  return Boolean(session?.stablecoin_settlement);
}

function stablecoinOutputs(session: PaySessionV2 | null): { role: string; address: string; amount_sompi: string | number }[] {
  const outputs = session?.stablecoin_settlement?.outputs;
  if (!Array.isArray(outputs)) return [];
  return outputs.filter((item) => item && typeof item.address === "string" && item.address.length > 0);
}

function remainingFiatText(session: PaySessionV2, currency: string): string | null {
  if (session.underpaid_fiat !== null && session.underpaid_fiat !== undefined && session.underpaid_fiat !== "") {
    return formatFiatDisplay(session.underpaid_fiat, currency);
  }
  const remSompi = parseSompiSafe(session.underpaid_sompi);
  const rateNum = Number(session.kas_usd_rate ?? session.rate_usd_per_kas ?? "");
  if (remSompi !== null && Number.isFinite(rateNum) && rateNum > 0) {
    const kasNum = Number(sompiToKasDecimal(remSompi));
    if (Number.isFinite(kasNum)) return formatFiatDisplay(kasNum * rateNum, currency);
  }
  return null;
}

function StatusStepper({ state }: { state: PayDisplayState }) {
  const activeIdx =
    state === "confirmed" ? 2 : state === "payment_detected" ? 1 : 0;

  return (
    <ol
      aria-label="Payment progress"
      data-testid="pay-status-stepper"
      className="grid grid-cols-3 gap-2 rounded-xl border border-zinc-800 bg-zinc-950/70 p-3"
    >
      {STEP_ORDER.map((step, idx) => {
        const done = idx < activeIdx || (state === "confirmed" && idx === 2);
        const current = idx === activeIdx && state !== "confirmed";
        return (
          <li
            key={step.key}
            data-step={step.key}
            data-active={current ? "true" : "false"}
            data-done={done ? "true" : "false"}
            className="flex min-w-0 flex-col items-center gap-1.5 text-center"
          >
            <span
              className={
                "flex h-6 w-6 items-center justify-center rounded-full text-xs font-semibold " +
                (done
                  ? "bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-500/50"
                  : current
                    ? "bg-teal-500/20 text-teal-200 ring-1 ring-teal-400/60"
                    : "bg-zinc-900 text-zinc-500 ring-1 ring-zinc-800")
              }
            >
              {done ? "✓" : idx + 1}
            </span>
            <span
              className={
                "text-xs leading-tight " +
                (done ? "font-medium text-emerald-300" : current ? "font-medium text-zinc-100" : "text-zinc-500")
              }
            >
              {step.label}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

export function PayLinkCheckout({ slug, buyKasEnabled = false }: { slug: string; buyKasEnabled?: boolean }) {
  const [link, setLink] = useState<PublicPaymentLink | null>(null);
  const [loadingLink, setLoadingLink] = useState(true);
  const [linkError, setLinkError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);

  const [customAmount, setCustomAmount] = useState("");
  const [buyerRefundAddress, setBuyerRefundAddress] = useState("");
  const [customError, setCustomError] = useState<string | null>(null);
  const [refreshNotSupported, setRefreshNotSupported] = useState(false);
  const [sessionOpenConflict, setSessionOpenConflict] = useState(false);
  const lastSessionBody = useRef<{ fiatAmount?: string; refundAddr?: string }>({});

  const [session, setSession] = useState<PaySessionV2 | null>(null);
  const [creatingSession, setCreatingSession] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [sessionError, setSessionError] = useState<string | null>(null);

  const [walletNotice, setWalletNotice] = useState<string | null>(null);
  const [walletBusy, setWalletBusy] = useState<WalletTargetId | null>(null);
  const [walletModalOpen, setWalletModalOpen] = useState(false);
  const [paymentDetailsOpen, setPaymentDetailsOpen] = useState(false);
  const [buyKasGuideOpen, setBuyKasGuideOpen] = useState(false);
  const [modalWalletBusy, setModalWalletBusy] = useState<WalletId | null>(null);
  const [modalWalletError, setModalWalletError] = useState<string | null>(null);
  const [txidBusy, setTxidBusy] = useState(false);
  const [txidStatus, setTxidStatus] = useState<string | null>(null);
  const [txidError, setTxidError] = useState<string | null>(null);
  const [injected, setInjected] = useState<{ kasware: boolean; kastle: boolean }>({ kasware: false, kastle: false });
  const [nowMs, setNowMs] = useState(() => Date.now());
  const quoteEpoch = useRef(0);
  const [onrampWidgetUrl, setOnrampWidgetUrl] = useState<string | null>(null);
  const onrampProbedFor = useRef<string | null>(null);
  // Session id whose on-ramp probe finished with the inline option disabled (fallback card link applies).
  const [buyerReceipt, setBuyerReceipt] = useState<BuyerTaxReceiptData | null>(null);

  useEffect(() => {
    setInjected(detectInjectedWallets());
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoadingLink(true);
    setLinkError(null);
    setNotFound(false);

    fetch("/api/pay/links/public/" + encodeURIComponent(slug), { cache: "no-store" })
      .then(async (res) => {
        if (cancelled) return;
        if (res.status === 404 || res.status === 204) {
          setNotFound(true);
          return;
        }
        const data = (await res.json().catch(() => null)) as (PublicPaymentLink & { error?: string }) | null;
        if (!res.ok || !data) {
          setLinkError(data?.error ?? "This payment link could not be loaded right now.");
          return;
        }
        setLink(data);
      })
      .catch(() => {
        if (!cancelled) setLinkError("Unable to reach KasGate Pay right now. Please try again.");
      })
      .finally(() => {
        if (!cancelled) setLoadingLink(false);
      });

    return () => {
      cancelled = true;
    };
  }, [slug]);

  const startSession = useCallback(
    async (fiatAmount?: string, refundAddr?: string) => {
      if (!link) return;
      setCreatingSession(true);
      setSessionError(null);
      setWalletNotice(null);
      setRefreshNotSupported(false);
      lastSessionBody.current = { fiatAmount, refundAddr };
      try {
        const body: Record<string, string> = {};
        if (fiatAmount) body.fiat_amount = fiatAmount;
        if (refundAddr && refundAddr.trim()) body.buyer_refund_address = refundAddr.trim();
        const res = await fetch("/api/pay/links/public/" + encodeURIComponent(link.slug) + "/sessions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
          cache: "no-store",
        });
        const data = (await res.json().catch(() => null)) as (PaySessionV2 & { error?: string; code?: string }) | null;
        if (!res.ok || !data || !data.session_id) {
          if (res.status === 410) {
            const code = String(data?.code ?? "").toLowerCase();
            const closed = code === "pay_link_expired" ? "expired" : "inactive";
            setLink((prev) => (prev ? { ...prev, status: closed } : prev));
            return;
          }
          if (res.status === 409) {
            const code = String(data?.code ?? "").toLowerCase();
            const msg = String(data?.error ?? "").toLowerCase();
            if (code === "stablecoin_payout_address_unavailable" || msg.includes("payout_address_unavailable")) {
              setSessionError("This merchant has not finished setting up " + link.settlement_asset + " payouts for this link yet. Please contact the merchant.");
              return;
            }
            const conflict = classifyLinkSessionConflict(res.status, data?.code, data?.error);
            if (conflict === "completed") {
              setSessionOpenConflict(false);
              setLink((prev) => (prev ? { ...prev, status: "completed" } : prev));
              return;
            }
            if (conflict === "session_open") {
              // Another checkout for this single-use link is still live: not the same as "already paid".
              setSessionOpenConflict(true);
              return;
            }
          }
          setSessionError(data?.error ?? "Could not create a payment quote. Please try again.");
          return;
        }
        quoteEpoch.current += 1;
        setSessionOpenConflict(false);
        setSession(data);
        setNowMs(Date.now());
      } catch {
        setSessionError("Network error while creating payment quote. Please try again.");
      } finally {
        setCreatingSession(false);
      }
    },
    [link],
  );

  useEffect(() => {
    if (
      link &&
      link.status === "active" &&
      link.amount_mode === "fixed" &&
      link.settlement_asset === "KAS" &&
      !session &&
      !creatingSession &&
      !sessionError &&
      !sessionOpenConflict
    ) {
      void startSession();
    }
  }, [link, session, creatingSession, sessionError, sessionOpenConflict, startSession]);

  const displayState = useMemo<PayDisplayState>(
    () => (session ? resolveDisplayState(session, nowMs) : "ready_to_pay"),
    [session, nowMs],
  );

  useEffect(() => {
    if (!session || displayState === "confirmed") return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [session, displayState]);

  useEffect(() => {
    if (!session?.session_id) return;
    if (displayState === "confirmed" || displayState === "failed" || displayState === "refunded") return;
    let cancelled = false;
    const poll = window.setInterval(async () => {
      try {
        const epoch = quoteEpoch.current;
        const res = await fetch("/api/pay/sessions/" + encodeURIComponent(session.session_id), { cache: "no-store" });
        if (!res.ok || cancelled) return;
        const updated = (await res.json().catch(() => null)) as PaySessionV2 | null;
        if (!cancelled && updated && updated.session_id && epoch === quoteEpoch.current) {
          setSession((prev) => mergeSession(prev, updated));
          setNowMs(Date.now());
        }
      } catch {
        /* retry on next interval */
      }
    }, displayState === "quote_expired" ? 12000 : 2500);
    return () => {
      cancelled = true;
      window.clearInterval(poll);
    };
  }, [session?.session_id, displayState]);

  async function refreshQuote() {
    if (!session?.session_id) return;
    setRefreshing(true);
    setSessionError(null);
    setWalletNotice(null);
    try {
      const res = await fetch("/api/pay/sessions/" + encodeURIComponent(session.session_id) + "/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        cache: "no-store",
      });
      const data = (await res.json().catch(() => null)) as (PaySessionV2 & { error?: string; code?: string }) | null;
      if (!res.ok || !data) {
        if (res.status === 409 && (data?.code === "session_not_refreshable" || String(data?.error ?? "").toLowerCase().includes("not refreshable"))) {
          setRefreshNotSupported(true);
          return;
        }
        setSessionError(data?.error ?? "Could not refresh quote right now. Try again.");
        return;
      }
      setRefreshNotSupported(false);
      quoteEpoch.current += 1;
      setSession((prev) => mergeSession(prev, data));
      setNowMs(Date.now());
    } catch {
      setSessionError("Network error while refreshing quote. Please try again.");
    } finally {
      setRefreshing(false);
    }
  }

  function handlePreSessionSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!link) return;
    let formattedAmount: string | undefined;
    if (link.amount_mode === "custom") {
      const trimmed = customAmount.trim();
      if (!/^(0|[1-9][0-9]{0,6})(?:\.[0-9]{1,2})?$/.test(trimmed) || !/[1-9]/.test(trimmed)) {
        setCustomError("Enter a valid positive amount (for example 12.50).");
        return;
      }
      const num = Number(trimmed);
      const min = link.min_fiat_amount !== null && link.min_fiat_amount !== undefined ? Number(link.min_fiat_amount) : null;
      const max = link.max_fiat_amount !== null && link.max_fiat_amount !== undefined ? Number(link.max_fiat_amount) : null;
      if (min !== null && Number.isFinite(min) && num < min) {
        setCustomError("Minimum amount is " + formatFiatDisplay(min, link.fiat_currency) + ".");
        return;
      }
      if (max !== null && Number.isFinite(max) && num > max) {
        setCustomError("Maximum amount is " + formatFiatDisplay(max, link.fiat_currency) + ".");
        return;
      }
      formattedAmount = num.toFixed(2);
    }
    const trimmedRefund = buyerRefundAddress.trim();
    if (link.settlement_asset !== "KAS") {
      if (!trimmedRefund) {
        setCustomError("Enter your Kaspa refund address (" + (IS_TESTNET ? "kaspatest:..." : "kaspa:...") + ") to continue.");
        return;
      }
      if (!isKaspaPayAddress(trimmedRefund)) {
        setCustomError("Enter a valid Kaspa refund address (" + (IS_TESTNET ? "kaspatest:..." : "kaspa:...") + ").");
        return;
      }
    }
    setCustomError(null);
    void startSession(formattedAmount, trimmedRefund || undefined);
  }

  const onrampEligible =
    session !== null &&
    (link?.settlement_asset ?? "KAS") === "KAS" &&
    !isStablecoinCheckoutFor(session) &&
    isOnrampEligible(session, displayState);

  // Probe the fiat on-ramp at most once per session id, and only while the session is eligible.
  // Any failure or disabled response leaves the option hidden with no error shown.
  useEffect(() => {
    const sessionId = session?.session_id;
    if (!sessionId) {
      setOnrampWidgetUrl(null);
      return;
    }
    if (!onrampEligible || onrampProbedFor.current === sessionId) return;
    onrampProbedFor.current = sessionId;
    setOnrampWidgetUrl(null);
    fetch("/api/pay/sessions/" + encodeURIComponent(sessionId) + "/onramp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
      cache: "no-store",
    })
      .then(async (res) => {
        const data: unknown = res.ok ? await res.json().catch(() => null) : null;
        const parsed = parseOnrampResponse(data);
        // Ignore a late answer that belongs to a session that is no longer current.
        if (onrampProbedFor.current !== sessionId) return;
        const widget = parsed.enabled && isSafeHttpsUrl(parsed.widget_url) ? parsed.widget_url : null;
        setOnrampWidgetUrl(widget);
      })
      .catch(() => {
        if (onrampProbedFor.current !== sessionId) return;
        setOnrampWidgetUrl(null);
      });
  }, [session?.session_id, onrampEligible]);

  const confirmedTxidRaw = session?.txid ?? session?.kas_tx_id ?? null;
  const confirmedTxid =
    typeof confirmedTxidRaw === "string" && /^[0-9a-fA-F]{64}$/.test(confirmedTxidRaw.trim())
      ? confirmedTxidRaw.trim().toLowerCase()
      : typeof confirmedTxidRaw === "string" && confirmedTxidRaw.trim()
        ? confirmedTxidRaw.trim()
        : null;
  // Signed receipts are stored by txid and served publicly by the gateway (GET /v1/receipts/{txid}).
  // Only link the receipt when the gateway actually attached one, so the link never points at a 404.
  const receiptPath = sessionSignedReceiptHref(session);
  const receiptUrl =
    receiptPath && /^https?:\/\//.test(GATEWAY_PUBLIC_URL) ? GATEWAY_PUBLIC_URL + receiptPath : null;
  const currency = session?.fiat_currency ?? link?.fiat_currency ?? "USD";
  const fiatAmountValue = session?.fiat_amount ?? session?.amount_usd ?? link?.fiat_amount;
  const stableOutputs = stablecoinOutputs(session);
  const isStablecoinCheckout = Boolean(session?.stablecoin_settlement) || (link?.settlement_asset ?? "KAS") !== "KAS";
  const depositAddress =
    session?.stablecoin_settlement?.deposit_address ||
    stableOutputs.find((item) => item.role === "swap_deposit")?.address ||
    session?.deposit_address ||
    "";

  const underpaidSompi = parseSompiSafe(session?.underpaid_sompi);
  const fullSompi = session ? sessionRequiredSompi(session) : null;
  const activeSompi = displayState === "underpaid" && underpaidSompi !== null ? underpaidSompi : fullSompi;
  const activeKasText = activeSompi !== null ? sompiToKasDecimal(activeSompi) : null;
  const fiatAndKas = formatFiatAndKas({
    fiatAmount: fiatAmountValue,
    fiatCurrency: currency,
    sompi: activeSompi,
  });
  const fiatDisplay = fiatAndKas.fiat;

  // Direct kUSDT (KCC-20) checkout on Testnet 10: never a kaspa: QR code, never a KAS wallet send.
  const isKusdtNamedCheckout = isKusdtCheckout(session) || isKusdtCheckout(link);
  const isKusdtCheckoutSession = KUSDT_TN10_ENABLED && isKusdtNamedCheckout;
  // Fail closed on Mainnet (or any non Testnet 10 build): a kUSDT order never falls back to a KAS QR code.
  const isKusdtBlockedHere = !KUSDT_TN10_ENABLED && isKusdtNamedCheckout;
  const kusdtDetails = useMemo(() => (isKusdtCheckoutSession ? kusdtPaymentDetails(session, link) : null), [isKusdtCheckoutSession, session, link]);

  const kaspaUri = useMemo(() => {
    if (isKusdtCheckoutSession || isKusdtBlockedHere) return null;
    if (!depositAddress || activeSompi === null) return null;
    try {
      return buildKaspaQrUri({
        address: depositAddress,
        amountSompi: activeSompi,
        message: optionalQrMessage(session?.memo ?? session?.intent_id ?? session?.session_id),
        network: KASPA_NETWORK,
        outputCount: stableOutputs.length >= 2 ? stableOutputs.length : 1,
      });
    } catch {
      return null;
    }
  }, [isKusdtCheckoutSession, isKusdtBlockedHere, depositAddress, activeSompi, session?.memo, session?.intent_id, session?.session_id, stableOutputs.length]);

  const expiresAtIso = sessionCountdownExpiry(session);
  const secondsLeft = useMemo(() => {
    if (!expiresAtIso) return null;
    const ms = Date.parse(expiresAtIso);
    if (!Number.isFinite(ms)) return null;
    return Math.max(0, Math.ceil((ms - nowMs) / 1000));
  }, [expiresAtIso, nowMs]);

  const confirmedSessionId = displayState === "confirmed" ? session?.session_id ?? null : null;
  useEffect(() => {
    if (!confirmedSessionId || !isValidPaySessionId(confirmedSessionId)) {
      setBuyerReceipt(null);
      return;
    }
    let cancelled = false;
    fetch("/api/pay/receipts/" + encodeURIComponent(confirmedSessionId), {
      cache: "no-store",
      headers: { Accept: "application/json" },
    })
      .then(async (res) => {
        if (cancelled || !res.ok) return;
        const data: unknown = await res.json().catch(() => null);
        const normalized = normalizeBuyerTaxReceipt(data);
        if (!cancelled && normalized) setBuyerReceipt(normalized);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [confirmedSessionId]);

  const resolvedBuyerReceipt = useMemo(() => {
    if (displayState !== "confirmed" || !session) return null;
    if (buyerReceipt && buyerReceipt.session_id === session.session_id) return buyerReceipt;
    return fromPaySession(session, link);
  }, [displayState, session, buyerReceipt, link]);

  const rateNumeric = Number(session?.kas_usd_rate ?? session?.rate_usd_per_kas ?? "");
  const rateSuffix = Number.isFinite(rateNumeric) && rateNumeric > 0 ? " · 1 KAS = $" + rateNumeric.toFixed(4) : "";

  async function handleSubmitTxid(submittedTxid: string) {
    if (!session?.session_id) return;
    setTxidBusy(true);
    setTxidError(null);
    setTxidStatus(null);
    try {
      const res = await fetch("/api/pay/sessions/" + encodeURIComponent(session.session_id) + "/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ txid: submittedTxid }),
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        const msg =
          data && typeof data === "object" && typeof (data as { error?: unknown }).error === "string"
            ? (data as { error: string }).error
            : "Could not verify that transaction ID yet. Wait a moment and try again.";
        setTxidError(msg);
        return;
      }
      if (data && typeof data === "object" && typeof (data as { session_id?: unknown }).session_id === "string") {
        setSession((prev) => mergeSession(prev, data as PaySessionV2));
      }
      setTxidStatus("Transaction ID submitted. Checking confirmation on Kaspa now…");
    } catch {
      setTxidError("Network error while checking that transaction ID. Try again in a moment.");
    } finally {
      setTxidBusy(false);
    }
  }

  async function handleModalWalletSelect(walletId: WalletId) {
    if (walletId === "qr") {
      setWalletModalOpen(false);
      setWalletNotice("Scan the local QR code or copy the payment details below.");
      return;
    }
    setModalWalletBusy(walletId);
    setModalWalletError(null);
    try {
      const adapter = getWalletAdapter(walletId);
      if (stableOutputs.length >= 2) {
        const out1 = stableOutputs[0];
        const out2 = stableOutputs[1];
        const s1 = parseSompiSafe(out1?.amount_sompi);
        const s2 = parseSompiSafe(out2?.amount_sompi);
        if (!out1 || !out2 || s1 === null || s2 === null || !adapter.capabilities.sendMultiOutput || !adapter.sendAtomicTwoOutput) {
          throw new Error(
            "Copy both outputs below and send them in one Kaspa transaction, then paste your transaction ID.",
          );
        }
        const { txid } = await adapter.sendAtomicTwoOutput(
          [
            { address: out1.address, sompi: s1 },
            { address: out2.address, sompi: s2 },
          ],
          { expectedGatewayNetwork: KASPA_NETWORK },
        );
        setWalletModalOpen(false);
        setWalletNotice("Payment sent! Confirming on Kaspa now…");
        await handleSubmitTxid(txid);
        return;
      }
      if (!depositAddress || activeSompi === null) {
        throw new Error("Payment details are not ready yet.");
      }
      const { txid } = await adapter.sendKaspa(depositAddress, activeSompi, {
        expectedGatewayNetwork: KASPA_NETWORK,
      });
      setWalletModalOpen(false);
      setWalletNotice("Payment sent! Confirming on Kaspa now…");
      await handleSubmitTxid(txid);
    } catch (err) {
      setModalWalletError(err instanceof Error ? err.message : "Wallet payment could not be completed.");
    } finally {
      setModalWalletBusy(null);
    }
  }

  async function handleWalletTap(walletId: WalletTargetId) {
    if (!kaspaUri || !depositAddress || activeSompi === null) return;
    setWalletBusy(walletId);
    setWalletNotice(null);
    try {
      const outcome = await payWithWalletTarget(walletId, depositAddress, activeSompi, kaspaUri, KASPA_NETWORK);
      if (outcome.kind === "broadcast") {
        setWalletNotice("Payment sent! Confirming on Kaspa now…");
      } else if (outcome.kind === "fallback_uri") {
        setWalletNotice(outcome.note);
        window.location.assign(outcome.uri);
      } else {
        setWalletNotice(outcome.message);
      }
    } finally {
      setWalletBusy(null);
    }
  }

  return (
    <div className="mx-auto max-w-xl px-4 pb-8 pt-12 sm:pb-12 sm:pt-16" data-testid="pay-link-checkout">
      <div className="mb-6 flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <KasGateMark className="h-6 w-auto" />
          <KaspaLogo className="h-5 w-5 flex-none" />
          <span className="text-sm font-medium text-zinc-200">KasGate Pay</span>
        </div>
        <span className="inline-flex items-center gap-1.5 rounded-full border border-zinc-800 bg-zinc-900/80 px-2.5 py-1 text-xs text-zinc-400">
          <ShieldCheck className="h-3.5 w-3.5 text-teal-400" aria-hidden />
          {IS_TESTNET ? "Testnet-10 Sandbox" : "Non custodial checkout"}
        </span>
      </div>

      {loadingLink ? (
        <div className="card p-8 text-center">
          <Spinner label="Loading payment link…" />
        </div>
      ) : notFound ? (
        <div className="card space-y-2 p-6 text-center" data-testid="pay-link-not-found">
          <h1 className="text-xl font-semibold text-zinc-100">Payment link not found</h1>
          <p className="text-sm text-zinc-400">Double check the URL with the merchant who sent it to you.</p>
          {slug === "demo" ? (
            <Link href="/pay" className="text-sm text-kas-400 underline">
              Go to KasGate Pay
            </Link>
          ) : null}
        </div>
      ) : linkError || !link ? (
        <div className="card space-y-3 p-6">
          <ErrorBanner message={linkError ?? "Unable to load payment link."} />
        </div>
      ) : link.status !== "active" ? (
        <div className="card space-y-3 p-6 text-center" data-testid={"pay-link-status-" + link.status}>
          {link.status === "completed" ? (
            <>
              <CheckCircle2 className="mx-auto h-10 w-10 text-emerald-400" aria-hidden />
              <h1 className="text-xl font-semibold text-zinc-100">This payment link is already paid</h1>
              <p className="text-sm text-zinc-400">
                {link.merchant_display_name} created this as a single use link and it has been completed.
              </p>
            </>
          ) : link.status === "expired" ? (
            <>
              <Clock className="mx-auto h-10 w-10 text-amber-400" aria-hidden />
              <h1 className="text-xl font-semibold text-zinc-100">This payment link has expired</h1>
              <p className="text-sm text-zinc-400">
                Ask {link.merchant_display_name} for a fresh payment link to continue.
              </p>
            </>
          ) : (
            <>
              <AlertTriangle className="mx-auto h-10 w-10 text-zinc-400" aria-hidden />
              <h1 className="text-xl font-semibold text-zinc-100">This payment link is currently unavailable</h1>
              <p className="text-sm text-zinc-400">
                {link.merchant_display_name} has paused this checkout link.
              </p>
            </>
          )}
        </div>
      ) : (
        <div className="card space-y-6 p-5 sm:p-6">
          <header className="space-y-1.5 border-b border-zinc-800 pb-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-xs font-medium uppercase tracking-wider text-teal-400" data-testid="pay-merchant-name">
                {link.merchant_display_name}
              </p>
              <span className="rounded-full border border-zinc-800 bg-zinc-900 px-2.5 py-0.5 text-[11px] text-zinc-400">
                {link.reusable ? "Reusable link" : "Single use link"}
              </span>
            </div>
            <h1 className="text-xl font-semibold text-zinc-100" data-testid="pay-link-title">
              {link.title}
            </h1>
            {link.description ? <p className="text-sm text-zinc-400">{link.description}</p> : null}
          </header>

          {sessionOpenConflict && !session ? (
            <div className="space-y-3 text-center" role="status" data-testid="pay-link-session-open">
              <Clock className="mx-auto h-10 w-10 text-amber-400" aria-hidden />
              <h2 className="text-xl font-semibold text-zinc-100">Another checkout is already in progress for this link</h2>
              <p className="text-sm text-zinc-400">
                This is a single use link, and another checkout for it is still open. If that checkout is yours, return to
                the tab or device where you started it. Otherwise, wait for it to finish or expire, then check again. If you
                already sent a payment, it will still be matched to the checkout it was sent for.
              </p>
              <button
                type="button"
                className="btn-primary w-full justify-center"
                disabled={creatingSession}
                onClick={() =>
                  void startSession(lastSessionBody.current.fiatAmount, lastSessionBody.current.refundAddr)
                }
                data-testid="session-open-check-again-btn"
              >
                <RefreshCw className={"h-4 w-4 " + (creatingSession ? "animate-spin" : "")} aria-hidden />
                {creatingSession ? "Checking…" : "Check again"}
              </button>
            </div>
          ) : (link.amount_mode === "custom" || link.settlement_asset !== "KAS") && !session ? (
            <form onSubmit={handlePreSessionSubmit} className="space-y-4" data-testid="custom-amount-form">
              {link.amount_mode === "fixed" ? (
                <div className="rounded-xl border border-zinc-800 bg-zinc-950/80 p-4 text-center">
                  <p className="text-xs uppercase tracking-wider text-zinc-500">Total due</p>
                  <p className="mt-1 text-3xl font-semibold tracking-tight text-zinc-100">
                    {formatFiatDisplay(link.fiat_amount, link.fiat_currency)}
                  </p>
                </div>
              ) : (
                <div>
                  <label htmlFor="custom-fiat-amount" className="label">
                    Amount ({link.fiat_currency || "USD"})
                  </label>
                  <div className="relative mt-1">
                    <input
                      id="custom-fiat-amount"
                      type="text"
                      inputMode="decimal"
                      className="input w-full text-lg font-medium"
                      placeholder="25.00"
                      value={customAmount}
                      onChange={(e) => setCustomAmount(e.target.value)}
                      data-testid="custom-amount-input"
                    />
                  </div>
                  {link.min_fiat_amount || link.max_fiat_amount ? (
                    <p className="mt-1.5 text-xs text-zinc-500">
                      {link.min_fiat_amount ? "Min " + formatFiatDisplay(link.min_fiat_amount, link.fiat_currency) : ""}
                      {link.min_fiat_amount && link.max_fiat_amount ? " · " : ""}
                      {link.max_fiat_amount ? "Max " + formatFiatDisplay(link.max_fiat_amount, link.fiat_currency) : ""}
                    </p>
                  ) : null}
                </div>
              )}
              {link.settlement_asset !== "KAS" ? (
                <div>
                  <label htmlFor="buyer-refund-address" className="label">
                    Your Kaspa refund address (required)
                  </label>
                  <input
                    id="buyer-refund-address"
                    type="text"
                    className="input mt-1 w-full font-mono text-xs"
                    placeholder={IS_TESTNET ? "kaspatest:..." : "kaspa:..."}
                    value={buyerRefundAddress}
                    onChange={(e) => setBuyerRefundAddress(e.target.value)}
                    data-testid="buyer-refund-address-input"
                  />
                  <p className="mt-1 text-xs text-zinc-500">
                    Required for {link.settlement_asset} checkout. Used only if a refund is needed.
                  </p>
                </div>
              ) : null}
              {customError ? (
                <p className="text-sm text-red-400" role="alert" data-testid="custom-amount-error">
                  {customError}
                </p>
              ) : null}
              <ErrorBanner message={sessionError} />
              <button
                type="submit"
                className="btn-primary w-full justify-center py-3 text-base"
                disabled={
                  creatingSession ||
                  (link.settlement_asset !== "KAS" && !isKaspaPayAddress(buyerRefundAddress.trim()))
                }
                data-testid="custom-amount-submit"
              >
                {creatingSession ? "Locking exchange rate…" : "Continue to payment"}
              </button>
            </form>
          ) : creatingSession && !session ? (
            <div className="py-6 text-center">
              <Spinner label="Locking your exchange rate…" />
            </div>
          ) : sessionError && !session ? (
            <div className="space-y-3">
              <ErrorBanner message={sessionError} />
              <button type="button" className="btn-primary w-full justify-center" onClick={() => void startSession()}>
                Try again
              </button>
            </div>
          ) : session ? (
            <div className="space-y-5" data-testid="pay-session-active">
              <div className="rounded-xl border border-zinc-800 bg-zinc-950/80 p-5 text-center" data-testid="pay-fiat-hero">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="font-medium text-teal-300" data-testid="pay-hero-merchant">
                    {link.merchant_display_name}
                  </span>
                  {displayState === "ready_to_pay" && secondsLeft !== null ? (
                    <span
                      className="inline-flex items-center gap-1 rounded-full border border-zinc-800 bg-zinc-900 px-2.5 py-0.5 font-mono text-zinc-200"
                      data-testid="pay-hero-countdown"
                    >
                      <Clock className="h-3 w-3 text-teal-400" aria-hidden />
                      {formatCountdown(secondsLeft)}
                    </span>
                  ) : null}
                </div>
                <p className="mt-3 text-xs uppercase tracking-wider text-zinc-500">Total due</p>
                <p
                  className="mt-1 text-4xl font-bold tracking-tight text-zinc-50 sm:text-5xl"
                  data-testid="pay-fiat-total"
                >
                  {fiatDisplay}
                </p>
                {fiatAndKas.kas ? (
                  <p className="mt-2 font-mono text-base font-medium text-zinc-300" data-testid="pay-kas-secondary">
                    {fiatAndKas.kas}
                  </p>
                ) : activeKasText ? (
                  <p className="mt-2 font-mono text-base font-medium text-zinc-300" data-testid="pay-kas-secondary">
                    {activeKasText} KAS
                  </p>
                ) : null}
              </div>

              <StatusStepper state={displayState} />

              {displayState === "ready_to_pay" ? (
                <div
                  className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-zinc-800 bg-zinc-950/60 px-3.5 py-2.5 text-xs"
                  data-testid="rate-lock-bar"
                >
                  <span className="inline-flex items-center gap-1.5 text-zinc-300">
                    <Clock className="h-3.5 w-3.5 text-teal-400" aria-hidden />
                    {secondsLeft !== null ? (
                      <>
                        Rate locked for{" "}
                        <strong className="font-mono text-zinc-100" data-testid="rate-countdown">
                          {formatCountdown(secondsLeft)}
                        </strong>
                      </>
                    ) : (
                      "Exchange rate locked"
                    )}
                  </span>
                  {!isStablecoinCheckout ? (
                  <button
                    type="button"
                    className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1 text-xs font-medium text-zinc-200 hover:border-zinc-500 disabled:opacity-50"
                    onClick={() => void refreshQuote()}
                    disabled={refreshing}
                    data-testid="refresh-quote-btn"
                  >
                    <RefreshCw className={"h-3.5 w-3.5 " + (refreshing ? "animate-spin" : "")} aria-hidden />
                    {refreshing ? "Refreshing…" : "Refresh quote"}
                  </button>
                  ) : null}
                </div>
              ) : null}

              {displayState === "quote_expired" ? (
                <div
                  className="space-y-3 rounded-xl border border-amber-500/40 bg-amber-500/10 p-4"
                  role="alert"
                  data-testid="state-quote-expired"
                >
                  <div className="flex items-start gap-2.5">
                    <AlertTriangle className="mt-0.5 h-5 w-5 flex-none text-amber-300" aria-hidden />
                    <div className="min-w-0">
                      <h2 className="text-sm font-semibold text-amber-200">Quote expired</h2>
                      <p className="mt-1 text-xs text-amber-100/90">
                        {isStablecoinCheckout && !link.reusable
                          ? "The locked exchange rate window ended before payment was received."
                          : "The locked exchange rate window ended before payment was received. Refresh to lock a new rate and continue."}
                      </p>
                    </div>
                  </div>
                  {isStablecoinCheckout && !link.reusable ? (
                    <p className="text-xs text-amber-100/90" data-testid="single-use-quote-expired-note">
                      This single use link&apos;s quote has expired and cannot be restarted here. Ask{" "}
                      {link.merchant_display_name} for a new payment link. If you already sent a payment, wait: it is
                      still checked automatically and will show here once detected.
                    </p>
                  ) : isStablecoinCheckout ? (
                    <button
                      type="button"
                      className="btn-primary w-full justify-center"
                      onClick={() => {
                        const prevFiat = session?.amount_usd ? String(session.amount_usd) : undefined;
                        setSession(null);
                        setRefreshNotSupported(false);
                        void startSession(prevFiat, buyerRefundAddress.trim() || undefined);
                      }}
                      disabled={creatingSession}
                      data-testid="start-fresh-quote-btn"
                    >
                      Start fresh quote
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="btn-primary w-full justify-center"
                      onClick={() => void refreshQuote()}
                      disabled={refreshing}
                      data-testid="expired-refresh-btn"
                    >
                      <RefreshCw className={"h-4 w-4 " + (refreshing ? "animate-spin" : "")} aria-hidden />
                      {refreshing ? "Locking fresh rate…" : "Refresh quote"}
                    </button>
                  )}
                </div>
              ) : null}

              {displayState === "underpaid" ? (
                <div
                  className="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-4"
                  role="alert"
                  data-testid="state-underpaid"
                >
                  <div className="flex items-start gap-2.5">
                    <AlertTriangle className="mt-0.5 h-5 w-5 flex-none text-amber-300" aria-hidden />
                    <div className="min-w-0">
                      <h2 className="text-sm font-semibold text-amber-200">Additional amount needed</h2>
                      <p className="mt-1 text-xs text-amber-100/90">
                        This checkout received a partial payment. Send the remaining{" "}
                        <strong className="text-amber-100" data-testid="underpaid-remaining">
                          {remainingFiatText(session, currency)
                            ? remainingFiatText(session, currency) + " (" + (activeKasText ?? "-") + " KAS)"
                            : (activeKasText ?? "-") + " KAS"}
                        </strong>{" "}
                        using the updated QR code or wallet button below to complete your order.
                      </p>
                    </div>
                  </div>
                </div>
              ) : null}

              {displayState === "payment_detected" ? (
                <div
                  className="flex items-center gap-3 rounded-xl border border-teal-500/40 bg-teal-500/10 p-4"
                  data-testid="state-payment-detected"
                >
                  <Spinner label="Payment detected. Finishing confirmation…" />
                </div>
              ) : null}

              {displayState === "confirmed" ? (
                <div className="space-y-4">
                  <div
                    className="print-hidden space-y-2 rounded-xl border border-emerald-500/40 bg-emerald-500/10 p-5 text-center"
                    data-testid="state-confirmed"
                  >
                    <CheckCircle2 className="mx-auto h-10 w-10 text-emerald-400" aria-hidden />
                    <h2 className="text-lg font-semibold text-emerald-200">Payment confirmed</h2>
                    <p className="text-sm text-emerald-100/90">
                      Your {fiatDisplay} payment to {link.merchant_display_name} is complete.
                    </p>
                    {confirmedTxid ? (
                      <div className="space-y-2 pt-2" data-testid="confirmed-txid-block">
                        <p className="break-all font-mono text-xs text-emerald-100/90" data-testid="confirmed-txid">
                          Transaction: {confirmedTxid}
                        </p>
                        <div className="flex flex-wrap items-center justify-center gap-2">
                          <CopyButton value={confirmedTxid} label="Copy transaction ID" />
                          {receiptUrl ? (
                            <a
                              href={receiptUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1 text-xs font-medium text-emerald-100 hover:border-emerald-400"
                              data-testid="confirmed-receipt-link"
                            >
                              <ExternalLink className="h-3 w-3" aria-hidden />
                              View signed receipt
                            </a>
                          ) : null}
                        </div>
                      </div>
                    ) : null}
                  </div>
                  {resolvedBuyerReceipt ? (
                    <BuyerTaxReceipt receipt={resolvedBuyerReceipt} testId="checkout-buyer-tax-receipt" />
                  ) : null}
                </div>
              ) : null}

              {isKusdtBlockedHere && session ? (
                <p className="rounded-xl border border-amber-700/60 bg-amber-950/40 p-4 text-sm text-amber-200" role="status" data-testid="kusdt-mainnet-gated">
                  kUSDT on Kaspa L1 is coming soon on Mainnet. Do not send a payment for this order. Ask the merchant for a Direct KAS or stablecoin checkout.
                </p>
              ) : null}

              {(displayState === "ready_to_pay" || displayState === "underpaid" || displayState === "payment_detected") && isKusdtCheckoutSession && session ? (
                <KusdtCheckoutPanel
                  sessionId={session.session_id}
                  details={kusdtDetails}
                  siteNetwork={KASPA_NETWORK}
                  onConfirmed={(data) => {
                    if (data && typeof data === "object" && typeof (data as { session_id?: unknown }).session_id === "string") {
                      setSession((prev) => mergeSession(prev, data as PaySessionV2));
                    }
                  }}
                />
              ) : null}

              {!isKusdtCheckoutSession && !isKusdtBlockedHere && (displayState === "ready_to_pay" || displayState === "underpaid") && stableOutputs.length >= 2 ? (
                <div className="space-y-3" data-testid="stablecoin-outputs">
                  {(() => {
                    const out1 = stableOutputs.find((o) => o.role === "swap_deposit") ?? stableOutputs[0];
                    const out2 = stableOutputs.find((o) => o.role === "protocol_fee") ?? stableOutputs[1];
                    const s1 = parseSompiSafe(out1?.amount_sompi);
                    const s2 = parseSompiSafe(out2?.amount_sompi);
                    if (!out1 || !out2 || s1 === null || s2 === null) return null;
                    return (
                      <KaspaQrCard
                        mode="atomic-two-output"
                        swapInputSompi={s1}
                        swapDepositAddress={out1.address}
                        protocolFeeSompi={s2}
                        treasuryAddress={out2.address}
                        settlementAsset={link.settlement_asset}
                        network={KASPA_NETWORK}
                        countdownLabel={secondsLeft !== null ? formatCountdown(secondsLeft) : null}
                        onSubmitTxid={handleSubmitTxid}
                        txidBusy={txidBusy}
                        txidStatus={txidStatus}
                        txidError={txidError}
                        testId="atomic-two-output-card"
                      />
                    );
                  })()}
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        setModalWalletError(null);
                        setWalletModalOpen(true);
                      }}
                      className="btn-secondary w-full justify-center text-sm"
                      data-testid="open-wallet-modal-btn"
                    >
                      <Wallet className="h-4 w-4" aria-hidden />
                      Choose wallet (KasWare, Kastle, KaspaCom)
                    </button>
                  </div>
                </div>
              ) : null}

              {!isKusdtCheckoutSession && !isKusdtBlockedHere && (displayState === "ready_to_pay" || displayState === "underpaid") && stableOutputs.length === 1 ? (
                <div className="space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/60 p-4" data-testid="stablecoin-outputs">
                  <div>
                    <h2 className="text-sm font-semibold text-zinc-100">Send this Kaspa payment</h2>
                    <p className="mt-1 text-xs text-zinc-400">
                      Output 1 is the {link.settlement_asset} conversion deposit.
                    </p>
                  </div>
                  <ol className="space-y-3">
                    {stableOutputs.map((output, index) => {
                      const amount = parseSompiSafe(output.amount_sompi);
                      const kas = amount !== null ? sompiToKasDecimal(amount) : null;
                      return (
                        <li key={output.role + output.address} className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-3" data-testid={"stablecoin-output-" + (index + 1)}>
                          <p className="text-xs font-medium uppercase tracking-wider text-teal-300">
                            Output {index + 1}: Conversion deposit
                          </p>
                          <p className="mt-2 break-all font-mono text-xs text-zinc-200" data-testid={"stablecoin-output-" + (index + 1) + "-address"}>
                            {output.address}
                          </p>
                          <p className="mt-1 font-mono text-sm text-zinc-100" data-testid={"stablecoin-output-" + (index + 1) + "-amount"}>
                            {kas ? kas + " KAS" : "-"}
                          </p>
                          <div className="mt-2 flex flex-wrap gap-2">
                            <CopyButton value={output.address} label={"Copy output " + (index + 1) + " address"} />
                            {kas ? <CopyButton value={kas} label={"Copy output " + (index + 1) + " amount"} /> : null}
                          </div>
                        </li>
                      );
                    })}
                  </ol>
                </div>
              ) : null}

              {(displayState === "ready_to_pay" || displayState === "underpaid") && kaspaUri && activeSompi !== null && stableOutputs.length <= 1 ? (
                <div className="space-y-4">
                  <KaspaQrCard
                    mode="single"
                    address={depositAddress}
                    amountSompi={activeSompi}
                    network={KASPA_NETWORK}
                    uri={kaspaUri}
                    countdownLabel={secondsLeft !== null ? formatCountdown(secondsLeft) : null}
                    hideSompiInline
                    onSubmitTxid={handleSubmitTxid}
                    txidBusy={txidBusy}
                    txidStatus={txidStatus}
                    txidError={txidError}
                    qrNode={
                      <QrCode
                        value={kaspaUri}
                        size={208}
                        label={"Kaspa payment QR code for " + fiatDisplay}
                        testId="kaspa-uri-qr"
                      />
                    }
                  />

                  <div className="space-y-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h2 className="flex items-center gap-1.5 text-xs font-medium uppercase tracking-wider text-zinc-400">
                        <Wallet className="h-3.5 w-3.5 text-teal-400" aria-hidden />
                        Pay with your wallet
                      </h2>
                      <div className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          onClick={() => {
                            setModalWalletError(null);
                            setWalletModalOpen(true);
                          }}
                          className="btn-secondary px-2.5 py-1 text-xs"
                          data-testid="open-wallet-modal-btn"
                        >
                          Choose wallet
                        </button>
                        <CopyButton value={kaspaUri} label="Copy payment link" className="text-xs" />
                      </div>
                    </div>
                    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3" data-testid="wallet-targets-grid">
                      {WALLET_TARGETS.map((wallet) => {
                        const detected =
                          (wallet.id === "kasware" && injected.kasware) ||
                          (wallet.id === "kastle" && injected.kastle);
                        return (
                          <button
                            key={wallet.id}
                            type="button"
                            onClick={() => void handleWalletTap(wallet.id)}
                            disabled={walletBusy !== null}
                            data-testid={"wallet-btn-" + wallet.id}
                            className="flex min-h-[54px] min-w-0 flex-col items-start justify-center rounded-xl border border-zinc-800 bg-zinc-950/80 px-3 py-2 text-left transition hover:border-teal-500/60 hover:bg-zinc-900 disabled:opacity-50"
                          >
                            <span className="flex w-full items-center justify-between gap-1 text-sm font-medium text-zinc-100">
                              <span className="truncate">{wallet.name}</span>
                              <ExternalLink className="h-3 w-3 flex-none text-zinc-500" aria-hidden />
                            </span>
                            <span className="mt-0.5 text-[11px] text-zinc-500">
                              {detected ? "Detected in browser" : wallet.hint}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                    {walletNotice ? (
                      <p
                        className="rounded-lg border border-zinc-800 bg-zinc-900/70 px-3 py-2 text-xs text-zinc-300"
                        data-testid="wallet-notice"
                      >
                        {walletNotice}
                      </p>
                    ) : null}
                  </div>
                </div>
              ) : null}

              <WalletConnectorModal
                open={walletModalOpen}
                onClose={() => setWalletModalOpen(false)}
                onSelect={(id) => void handleModalWalletSelect(id)}
                mode="pay"
                busyId={modalWalletBusy}
                error={modalWalletError}
                hideQrOption={stableOutputs.length >= 2}
              />

              {onrampEligible && onrampWidgetUrl && onrampProbedFor.current === session?.session_id && isSafeHttpsUrl(onrampWidgetUrl) ? (
                <div
                  className="space-y-2.5 rounded-xl border border-zinc-800 bg-zinc-950/60 p-4"
                  data-testid="onramp-option"
                >
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="text-xs font-medium uppercase tracking-wider text-zinc-400">Don&apos;t have KAS yet?</h2>
                  </div>
                  <a
                    href={onrampWidgetUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-secondary w-full justify-center text-sm"
                    data-testid="onramp-card-link"
                  >
                    <ExternalLink className="h-4 w-4" aria-hidden />
                    Pay with Card / Apple Pay
                  </a>
                  <p className="text-xs leading-relaxed text-zinc-400" data-testid="onramp-disclosure">
                    {ONRAMP_DISCLOSURE} Opens our fiat partner in a new tab. This page keeps checking for your payment
                    and updates automatically once it is sent.
                  </p>
                </div>
              ) : null}

              {(displayState === "ready_to_pay" || displayState === "underpaid" || displayState === "payment_detected") &&
              !isKusdtCheckoutSession &&
              !isKusdtBlockedHere ? (
                <div className="rounded-xl border border-zinc-800 bg-zinc-950/60" data-testid="payment-details-section">
                  <button
                    type="button"
                    onClick={() => setPaymentDetailsOpen((open) => !open)}
                    aria-expanded={paymentDetailsOpen}
                    aria-controls="pay-payment-details-panel"
                    data-testid="payment-details-toggle"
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
                      id="pay-payment-details-panel"
                      data-testid="payment-details-panel"
                      className="space-y-2 border-t border-zinc-800 px-4 py-3 text-xs text-zinc-400"
                    >
                      {activeSompi !== null ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>Exact sompi</span>
                          <span className="font-mono text-zinc-200" data-testid="payment-details-sompi">
                            {activeSompi.toString()} sompi
                          </span>
                        </div>
                      ) : null}
                      {rateSuffix ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>Locked rate</span>
                          <span className="font-mono text-zinc-200">{rateSuffix.replace(/^\s*·\s*/, "")}</span>
                        </div>
                      ) : null}
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span>Settlement rail</span>
                        <span className="text-zinc-200">
                          {isStablecoinCheckout ? link.settlement_asset + " auto settlement" : "Direct KAS on Kaspa L1"}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span>Outputs and fee</span>
                        <span className="text-zinc-200">
                          {stableOutputs.length >= 2
                            ? "Two outputs in one transaction (conversion deposit and service fee)"
                            : isStablecoinCheckout
                              ? "Single output to conversion deposit (0% on chain fee)"
                              : "Single output straight to merchant address"}
                        </span>
                      </div>
                      {session.session_id ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>Quote reference</span>
                          <span className="break-all font-mono text-[11px] text-zinc-300">{session.session_id}</span>
                        </div>
                      ) : null}
                      {session.stablecoin_settlement?.status ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>Conversion status</span>
                          <span className="font-mono text-zinc-200">{session.stablecoin_settlement.status}</span>
                        </div>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}

              {(IS_TESTNET || buyKasEnabled) &&
              (displayState === "ready_to_pay" || displayState === "underpaid") &&
              !isKusdtCheckoutSession &&
              !isKusdtBlockedHere &&
              !(onrampEligible && onrampWidgetUrl && onrampProbedFor.current === session?.session_id && isSafeHttpsUrl(onrampWidgetUrl)) ? (() => {
                const buyKasHref = buildBuyKasWithCardHref(session?.amount_usd ?? link?.fiat_amount);
                const externalHref = IS_TESTNET ? TESTNET_FAUCET_URL : buyKasHref;
                return (
                  <div
                    className="rounded-xl border border-zinc-800 bg-zinc-950/60"
                    data-testid="buy-kas-with-card"
                  >
                    <button
                      type="button"
                      onClick={() => setBuyKasGuideOpen((open) => !open)}
                      aria-expanded={buyKasGuideOpen}
                      aria-controls="pay-dont-have-kas-panel"
                      data-testid="dont-have-kas-toggle"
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
                        id="pay-dont-have-kas-panel"
                        data-testid="dont-have-kas-panel"
                        className="space-y-3 border-t border-zinc-800 px-4 py-3.5"
                      >
                        {IS_TESTNET ? (
                          stableOutputs.length >= 2 ? (
                            <ol className="list-decimal space-y-1.5 pl-4 text-xs leading-relaxed text-zinc-300" data-testid="dont-have-kas-atomic-steps">
                              <li>
                                Get free Testnet KAS from the Kaspa Testnet 10 faucet and receive it in your own Kaspa
                                wallet first.
                              </li>
                              <li>
                                Send both required outputs in one transaction from your Kaspa wallet, then return to
                                this open invoice tab while confirmation completes.
                              </li>
                            </ol>
                          ) : (
                            <ol className="list-decimal space-y-1.5 pl-4 text-xs leading-relaxed text-zinc-300" data-testid="dont-have-kas-single-steps">
                              <li>
                                Get free Testnet KAS from the Kaspa Testnet 10 faucet.
                              </li>
                              <li>
                                Send the exact KAS amount to this payment address or your own Kaspa wallet, then return
                                to this open invoice tab.
                              </li>
                            </ol>
                          )
                        ) : stableOutputs.length >= 2 ? (
                          <ol className="list-decimal space-y-1.5 pl-4 text-xs leading-relaxed text-zinc-300" data-testid="dont-have-kas-atomic-steps">
                            <li>
                              Buy KAS with card through our non custodial fiat on ramp partner and receive the KAS in
                              your own Kaspa wallet first.
                            </li>
                            <li>
                              Send both required outputs in one transaction from your Kaspa wallet, then return to this
                              open invoice tab while confirmation completes.
                            </li>
                          </ol>
                        ) : (
                          <ol className="list-decimal space-y-1.5 pl-4 text-xs leading-relaxed text-zinc-300" data-testid="dont-have-kas-single-steps">
                            <li>
                              Buy KAS with card through our non custodial fiat on ramp partner in a new tab.
                            </li>
                            <li>
                              Send the exact KAS amount to this payment address or your own Kaspa wallet, then return to
                              this open invoice tab.
                            </li>
                          </ol>
                        )}
                        {depositAddress || activeKasText ? (
                          <div className="flex flex-wrap gap-2">
                            {depositAddress ? (
                              <CopyButton value={depositAddress} label="Copy payment address" className="text-xs" />
                            ) : null}
                            {activeKasText ? (
                              <CopyButton value={activeKasText} label="Copy exact KAS amount" className="text-xs" />
                            ) : null}
                          </div>
                        ) : null}
                        <a
                          href={externalHref}
                          target="_blank"
                          rel="noopener noreferrer"
                          onClick={(e) => {
                            e.preventDefault();
                            openExternalWithFallback(externalHref);
                          }}
                          className="btn-secondary w-full justify-center text-sm"
                          data-testid="buy-kas-with-card-link"
                          data-testnet-faucet-link={IS_TESTNET ? "" : undefined}
                        >
                          <ExternalLink className="h-4 w-4" aria-hidden />
                          {IS_TESTNET ? "Get free Testnet KAS" : "Buy KAS with card"}
                        </a>
                        <p className="text-xs leading-relaxed text-zinc-400" data-testid="buy-kas-with-card-note">
                          {IS_TESTNET
                            ? "On Mainnet, this opens our non custodial card on ramp with your exact USD amount prefilled."
                            : `${BUY_KAS_WITH_CARD_NOTE} Opens our non custodial fiat on ramp partner in a new tab so this checkout tab and countdown timer stay open.`}
                        </p>
                      </div>
                    ) : null}
                  </div>
                );
              })() : null}

              {refreshNotSupported && !link.reusable ? (
                <div
                  className="space-y-2.5 rounded-xl border border-zinc-700 bg-zinc-900/80 p-3.5 text-xs text-zinc-200"
                  role="status"
                  data-testid="refresh-not-supported"
                >
                  <p>
                    This stablecoin quote cannot be extended in place, and this single use link cannot start a new quote
                    here. Ask {link.merchant_display_name} for a new payment link. If you already sent a payment, wait: it
                    is still checked automatically.
                  </p>
                </div>
              ) : refreshNotSupported ? (
                <div
                  className="space-y-2.5 rounded-xl border border-zinc-700 bg-zinc-900/80 p-3.5 text-xs text-zinc-200"
                  role="status"
                  data-testid="refresh-not-supported"
                >
                  <p>This stablecoin quote cannot be extended in place. Start a fresh quote to lock a new exchange rate.</p>
                  <button
                    type="button"
                    className="btn-secondary text-xs"
                    onClick={() => {
                      const prevFiat = session?.amount_usd ? String(session.amount_usd) : undefined;
                      setSession(null);
                      setRefreshNotSupported(false);
                      void startSession(prevFiat, buyerRefundAddress.trim() || undefined);
                    }}
                    data-testid="start-fresh-quote-btn"
                  >
                    Start fresh quote
                  </button>
                </div>
              ) : null}
              <ErrorBanner message={sessionError} />
            </div>
          ) : null}
        </div>
      )}

      {/* Subtle trust badge at the foot of the hosted checkout (link and payment session screens). */}
      <footer className="mt-8 flex justify-center opacity-80" data-testid="pay-checkout-powered-by">
        <PoweredByKaspa />
      </footer>
    </div>
  );
}
