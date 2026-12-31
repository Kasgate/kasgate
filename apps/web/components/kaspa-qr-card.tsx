"use client";

import { AlertTriangle, CheckCircle2, Clock, QrCode as QrIcon, Send, Smartphone } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { IS_TESTNET, KASPA_NETWORK } from "@/lib/config";
import {
  buildKaspaQrUri,
  buildPlainKaspaQrAddress,
  optionalQrMessage,
  formatAtomicTwoOutputDetails,
  formatSompiAsKas,
  renderKaspaQrSvgData,
} from "@/lib/kaspa-qr";
import {
  getWalletHandoffFallbackHint,
  QR_WALLET_FORMAT_HINT,
  startWalletHandoffFallback,
} from "@/lib/pay-phase-c";
import type { KaspaNetwork } from "@/lib/types";
import { CopyButton } from "./copy-button";
import { ExchangePaySteps } from "./exchange-pay-steps";

const TXID_RE = /^[0-9a-f]{64}$/i;

export interface SingleOutputQrCardProps {
  mode: "single";
  address: string;
  amountSompi: bigint | string | number;
  network?: KaspaNetwork;
  /** Optional ASCII message (<= 64 bytes). */
  message?: string;
  /** Optional pre-built URI (if caller already built a canonical URI). */
  uri?: string;
  /** Optional custom QR node (for example, an existing local SVG component). */
  qrNode?: ReactNode;
  title?: string;
  countdownLabel?: string | null;
  /** When true, omits inline sompi text because the parent checkout places sompi inside Payment details. */
  hideSompiInline?: boolean;
  onSubmitTxid?: (txid: string) => Promise<void> | void;
  txidBusy?: boolean;
  txidStatus?: string | null;
  txidError?: string | null;
  testId?: string;
}

export interface AtomicTwoOutputQrCardProps {
  mode: "atomic-two-output";
  swapInputSompi: bigint | string | number;
  swapDepositAddress: string;
  protocolFeeSompi: bigint | string | number;
  treasuryAddress: string;
  settlementAsset?: string;
  network?: KaspaNetwork;
  countdownLabel?: string | null;
  onSubmitTxid?: (txid: string) => Promise<void> | void;
  txidBusy?: boolean;
  txidStatus?: string | null;
  txidError?: string | null;
  testId?: string;
}

export type KaspaQrCardProps = SingleOutputQrCardProps | AtomicTwoOutputQrCardProps;

function TxidFallbackForm({
  onSubmitTxid,
  busy,
  status,
  error,
}: {
  onSubmitTxid: (txid: string) => Promise<void> | void;
  busy?: boolean;
  status?: string | null;
  error?: string | null;
}) {
  const [txid, setTxid] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const cleaned = txid.trim().toLowerCase();
    if (!TXID_RE.test(cleaned)) {
      setLocalError("Enter a valid 64 character Kaspa transaction ID.");
      return;
    }
    setLocalError(null);
    await onSubmitTxid(cleaned);
  }

  return (
    <form
      onSubmit={(e) => void handleSubmit(e)}
      className="space-y-2 rounded-lg border border-zinc-800 bg-zinc-900/60 p-3"
      data-testid="txid-fallback-form"
    >
      <label className="block text-xs font-medium text-zinc-200" htmlFor="kaspa-txid-fallback">
        Already sent the payment? Paste your transaction ID
      </label>
      <div className="flex min-w-0 flex-col gap-2 sm:flex-row">
        <input
          id="kaspa-txid-fallback"
          type="text"
          value={txid}
          onChange={(e) => {
            setTxid(e.target.value);
            if (localError) setLocalError(null);
          }}
          placeholder="64 character Kaspa txid"
          autoComplete="off"
          spellCheck={false}
          disabled={busy}
          data-testid="txid-fallback-input"
          className="min-w-0 flex-1 rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 font-mono text-xs text-zinc-100 placeholder:text-zinc-500 focus:border-teal-500 focus:outline-none"
        />
        <button
          type="submit"
          disabled={busy || !txid.trim()}
          data-testid="txid-fallback-submit"
          className="btn-secondary shrink-0 justify-center px-3 py-2 text-xs disabled:opacity-50"
        >
          <Send className="h-3.5 w-3.5" aria-hidden />
          {busy ? "Checking…" : "Check txid"}
        </button>
      </div>
      {localError ? (
        <p className="text-xs text-rose-300" role="alert">
          {localError}
        </p>
      ) : null}
      {error ? (
        <p className="text-xs text-rose-300" role="alert">
          {error}
        </p>
      ) : null}
      {status ? (
        <p className="flex items-center gap-1.5 text-xs text-emerald-300" role="status">
          <CheckCircle2 className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>{status}</span>
        </p>
      ) : null}
    </form>
  );
}

/**
 * Universal local kaspa: QR and Direct Address Fallback card.
 *
 * Enforces fail-closed atomic two-output rules: never renders a single-output QR code when
 * mode === "atomic-two-output". Renders crisp local inline SVG QR codes with zero remote APIs.
 */
export function KaspaQrCard(props: KaspaQrCardProps) {
  const network = props.network ?? KASPA_NETWORK;
  const networkBadge = network === "kaspa:mainnet" || !IS_TESTNET ? "Mainnet" : "Testnet 10";

  const [qrMode, setQrMode] = useState<"amount" | "plain-address">("amount");
  const [walletFallbackVisible, setWalletFallbackVisible] = useState(false);
  const fallbackCleanupRef = useRef<(() => void) | null>(null);

  const singleData = useMemo(() => {
    if (props.mode !== "single") return null;
    try {
      // Always build through kaspa-qr so address, amount, and the 64 byte ASCII message rules are enforced.
      const uri = buildKaspaQrUri({
        address: props.address,
        amountSompi: props.amountSompi,
        network,
        message: props.message !== undefined ? optionalQrMessage(props.message) : undefined,
        outputCount: 1,
      });
      const plainAddress = buildPlainKaspaQrAddress({
        address: props.address,
        network,
        outputCount: 1,
      });
      const kas = formatSompiAsKas(props.amountSompi);
      const svg = renderKaspaQrSvgData(uri, {
        size: 208,
        ariaLabel: props.title ?? "Kaspa payment QR code",
      });
      const plainSvg = renderKaspaQrSvgData(plainAddress, {
        size: 208,
        ariaLabel: "Plain Kaspa address QR code",
      });
      return { uri, plainAddress, kas, svg, plainSvg, sompiText: BigInt(props.amountSompi).toString() };
    } catch {
      return null;
    }
  }, [props, network]);

  useEffect(() => {
    fallbackCleanupRef.current?.();
    fallbackCleanupRef.current = null;
    setWalletFallbackVisible(false);
    return () => {
      fallbackCleanupRef.current?.();
      fallbackCleanupRef.current = null;
    };
  }, [singleData?.uri]);

  function handleOpenWalletClick() {
    fallbackCleanupRef.current?.();
    setWalletFallbackVisible(false);
    fallbackCleanupRef.current = startWalletHandoffFallback(() => {
      setWalletFallbackVisible(true);
    });
  }

  const atomicData = useMemo(() => {
    if (props.mode !== "atomic-two-output") return null;
    try {
      return formatAtomicTwoOutputDetails({
        swapInputSompi: props.swapInputSompi,
        swapDepositAddress: props.swapDepositAddress,
        protocolFeeSompi: props.protocolFeeSompi,
        treasuryAddress: props.treasuryAddress,
        settlementAsset: props.settlementAsset,
        network,
      });
    } catch {
      return null;
    }
  }, [props, network]);

  if (props.mode === "atomic-two-output") {
    if (!atomicData) return null;
    return (
      <div
        className="min-w-0 space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/70 p-4"
        data-testid={props.testId ?? "atomic-two-output-card"}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-zinc-100">Send both Kaspa outputs in one transaction</h2>
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded-full border border-teal-500/40 bg-teal-500/10 px-2.5 py-0.5 text-[11px] font-medium text-teal-200">
              {networkBadge}
            </span>
            {props.countdownLabel ? (
              <span className="inline-flex items-center gap-1 rounded-full border border-zinc-700 bg-zinc-900 px-2.5 py-0.5 font-mono text-[11px] text-zinc-300">
                <Clock className="h-3 w-3 text-teal-400" aria-hidden />
                {props.countdownLabel}
              </span>
            ) : null}
          </div>
        </div>

        <div
          className="flex items-start gap-2.5 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-100"
          role="note"
          data-testid="atomic-two-output-notice"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 flex-none text-amber-300" aria-hidden />
          <p className="min-w-0 leading-relaxed">
            <strong>Both outputs must be sent in ONE Kaspa transaction.</strong> Standard single output QR codes are
            disabled for {atomicData.settlementAsset} settlement so funds are never split across two separate
            transactions.
          </p>
        </div>

        <ol className="space-y-3">
          <li
            className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-900/60 p-3"
            data-testid="stablecoin-output-1"
          >
            <p className="text-xs font-medium uppercase tracking-wider text-teal-300">
              Output 1: {atomicData.settlementAsset} conversion deposit
            </p>
            <p
              className="mt-2 break-all font-mono text-xs text-zinc-200"
              data-testid="stablecoin-output-1-address"
            >
              {atomicData.output1.address}
            </p>
            <p className="mt-1 font-mono text-sm text-zinc-100" data-testid="stablecoin-output-1-amount">
              {atomicData.output1.kas} KAS
            </p>
            <p className="font-mono text-[11px] text-zinc-500">{atomicData.output1.sompi.toString()} sompi</p>
            <div className="mt-2 flex flex-wrap gap-2">
              <CopyButton value={atomicData.output1.address} label="Copy output 1 address" />
              <CopyButton value={atomicData.output1.kas} label="Copy output 1 amount" />
            </div>
          </li>

          <li
            className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-900/60 p-3"
            data-testid="stablecoin-output-2"
          >
            <p className="text-xs font-medium uppercase tracking-wider text-teal-300">
              Output 2: KasGate service fee
            </p>
            <p
              className="mt-2 break-all font-mono text-xs text-zinc-200"
              data-testid="stablecoin-output-2-address"
            >
              {atomicData.output2.address}
            </p>
            <p className="mt-1 font-mono text-sm text-zinc-100" data-testid="stablecoin-output-2-amount">
              {atomicData.output2.kas} KAS
            </p>
            <p className="font-mono text-[11px] text-zinc-500">{atomicData.output2.sompi.toString()} sompi</p>
            <div className="mt-2 flex flex-wrap gap-2">
              <CopyButton value={atomicData.output2.address} label="Copy output 2 address" />
              <CopyButton value={atomicData.output2.kas} label="Copy output 2 amount" />
            </div>
          </li>
        </ol>

        <p className="text-xs text-zinc-400">
          Combined total: <strong className="font-mono text-zinc-200">{atomicData.totalKas} KAS</strong> (
          {atomicData.totalSompi.toString()} sompi) in one atomic transaction.
        </p>

        {props.onSubmitTxid ? (
          <TxidFallbackForm
            onSubmitTxid={props.onSubmitTxid}
            busy={props.txidBusy}
            status={props.txidStatus}
            error={props.txidError}
          />
        ) : null}
      </div>
    );
  }

  if (!singleData) return null;

  return (
    <div
      className="min-w-0 space-y-4 rounded-xl border border-zinc-800 bg-zinc-950/70 p-4"
      data-testid={props.testId ?? "kaspa-qr-card"}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 text-xs font-medium uppercase tracking-wider text-zinc-300">
          <QrIcon className="h-3.5 w-3.5 text-teal-400" aria-hidden />
          {props.title ?? "Scan or copy payment details"}
        </span>
        <div className="flex flex-wrap items-center gap-2">
          <span className="rounded-full border border-teal-500/40 bg-teal-500/10 px-2.5 py-0.5 text-[11px] font-medium text-teal-200">
            {networkBadge}
          </span>
          {props.countdownLabel ? (
            <span className="inline-flex items-center gap-1 rounded-full border border-zinc-700 bg-zinc-900 px-2.5 py-0.5 font-mono text-[11px] text-zinc-300">
              <Clock className="h-3 w-3 text-teal-400" aria-hidden />
              {props.countdownLabel}
            </span>
          ) : null}
        </div>
      </div>

      <div className="flex flex-col items-center gap-3">
        <a
          href={singleData.uri}
          onClick={handleOpenWalletClick}
          className="btn-primary w-full justify-center py-3 text-base font-semibold sm:w-auto sm:px-5 sm:py-2.5 sm:text-sm"
          data-testid="open-kaspa-uri"
        >
          <Smartphone className="h-4 w-4" aria-hidden />
          Open in Kaspa wallet
        </a>
        {walletFallbackVisible ? (
          <p
            className="max-w-sm rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-center text-xs leading-relaxed text-amber-100"
            role="status"
            data-testid="wallet-handoff-fallback-hint"
          >
            {getWalletHandoffFallbackHint(singleData.uri, network !== "kaspa:mainnet")}
          </p>
        ) : null}

        <div className="rounded-xl bg-white p-3 shadow-sm">
          {qrMode === "plain-address" ? (
            <svg
              viewBox={singleData.plainSvg.viewBox}
              width={singleData.plainSvg.size}
              height={singleData.plainSvg.size}
              role="img"
              aria-label="Plain Kaspa address QR code"
              className="max-w-full rounded-md bg-white"
              shapeRendering="crispEdges"
              data-testid="kaspa-plain-address-qr-svg"
            >
              <rect width={singleData.plainSvg.dim} height={singleData.plainSvg.dim} fill="#FFFFFF" />
              <path d={singleData.plainSvg.path} fill="#000000" />
            </svg>
          ) : props.qrNode ? (
            props.qrNode
          ) : (
            <svg
              viewBox={singleData.svg.viewBox}
              width={singleData.svg.size}
              height={singleData.svg.size}
              role="img"
              aria-label={props.title ?? "Kaspa payment QR code"}
              className="max-w-full rounded-md bg-white"
              shapeRendering="crispEdges"
              data-testid="kaspa-local-qr-svg"
            >
              <rect width={singleData.svg.dim} height={singleData.svg.dim} fill="#FFFFFF" />
              <path d={singleData.svg.path} fill="#000000" />
            </svg>
          )}
        </div>

        <div className="flex flex-col items-center gap-1.5 text-center">
          <div className="inline-flex rounded-lg border border-zinc-800 bg-zinc-900 p-0.5 text-xs" role="group" aria-label="QR code format">
            <button
              type="button"
              onClick={() => setQrMode("amount")}
              aria-pressed={qrMode === "amount"}
              data-testid="qr-mode-amount"
              className={
                "rounded-md px-2.5 py-1 font-medium transition " +
                (qrMode === "amount" ? "bg-teal-500/20 text-teal-200" : "text-zinc-400 hover:text-zinc-200")
              }
            >
              Amount QR
            </button>
            <button
              type="button"
              onClick={() => setQrMode("plain-address")}
              aria-pressed={qrMode === "plain-address"}
              data-testid="qr-mode-plain-address"
              className={
                "rounded-md px-2.5 py-1 font-medium transition " +
                (qrMode === "plain-address" ? "bg-teal-500/20 text-teal-200" : "text-zinc-400 hover:text-zinc-200")
              }
            >
              Plain address QR
            </button>
          </div>
          <p className="max-w-xs text-xs leading-relaxed text-zinc-300" data-testid="qr-wallet-format-hint">
            {QR_WALLET_FORMAT_HINT}
          </p>
          <p className="max-w-xs text-xs leading-relaxed text-zinc-400" data-testid="qr-plain-fallback-note">
            Wallet rejects amount links? Scan the plain address QR or copy address and exact KAS below.
          </p>
        </div>

        <p className="text-center text-xs text-zinc-500">
          Works with Kaspium, Tangem, Ledger, OneKey, Kaspa NG, KasWare, Kastle, and KaspaCom.
        </p>
      </div>

      <div className="space-y-2 rounded-lg border border-zinc-800 bg-zinc-900/60 p-3">
        <div className="min-w-0">
          <p className="text-[11px] uppercase tracking-wider text-zinc-500">Kaspa address</p>
          <p className="mt-0.5 break-all font-mono text-xs text-zinc-200" data-testid="qr-card-address">
            {singleData.plainAddress}
          </p>
        </div>
        <div className="min-w-0">
          <p className="text-[11px] uppercase tracking-wider text-zinc-500">Exact amount</p>
          <p className="mt-0.5 font-mono text-sm font-semibold text-zinc-100" data-testid="qr-card-amount">
            {singleData.kas} KAS
            {!props.hideSompiInline ? (
              <>
                {" "}
                <span className="text-[11px] font-normal text-zinc-500">({singleData.sompiText} sompi)</span>
              </>
            ) : null}
          </p>
        </div>
      </div>

      <ExchangePaySteps>
        <div className="flex min-w-0 flex-wrap justify-center gap-2">
          <CopyButton value={singleData.plainAddress} label="Copy address" />
          <CopyButton value={singleData.kas} label="Copy KAS amount" />
        </div>
      </ExchangePaySteps>

      {props.onSubmitTxid ? (
        <TxidFallbackForm
          onSubmitTxid={props.onSubmitTxid}
          busy={props.txidBusy}
          status={props.txidStatus}
          error={props.txidError}
        />
      ) : null}
    </div>
  );
}
