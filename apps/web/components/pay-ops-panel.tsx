"use client";

import { ChevronDown, ChevronLeft, ChevronRight, Download, ExternalLink, FileCheck2, Printer, RotateCcw, Search, ShieldCheck, Undo2, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { buildItemizedReceipt, isValidOrderRef, kaspaPayPrefix, rawItemizedReceipt } from "@/lib/kasgate-pay";
import { GATEWAY_PUBLIC_URL, IS_TESTNET, NETWORK_LABEL } from "@/lib/config";
import { kaspaTxExplorerUrl, payOrderSignedReceiptHref } from "@/lib/dashboard-ux";
import { KasGateMark } from "./kasgate-mark";
import {
  dayToIso,
  EXPORT_ASSETS,
  hasItemizedReceipt,
  isRefundable,
  isRefundRecipient,
  isValidPayoutTxHash,
  reconciliationStep,
  RECONCILIATION_STATUSES,
  REFUND_ASSETS,
  safePayoutUri,
  type CreatePayRefundResponse,
  type ExportAsset,
  type PayOrder,
  type PayOrdersPage,
  type PayRefund,
  type RefundAsset,
} from "@/lib/pay-ops";
import { formatDateTime, formatUsd, shortHash } from "@/lib/format";
import { isValidRange, type DateRange } from "@/lib/range";
import {
  buildPayoutExplorerUrl,
  BUYER_RECEIPT_COPY,
  downloadBuyerTaxReceiptCsv,
  fromPayOrder,
  isOrderSettled,
  isValidPaySessionId,
  payoutExplorerLabel,
  withPublicReceiptItemNames,
} from "@/lib/buyer-receipt";
import { BuyerTaxReceipt } from "./buyer-tax-receipt";
import { CopyButton } from "./copy-button";
import { ItemizedReceipt, itemizedReceiptJson } from "./itemized-receipt";
import { QrCode } from "./qr-code";
import { ErrorBanner, Spinner } from "./ui";

const PAGE_SIZE = 25;
const STATUS_LABELS: Record<(typeof RECONCILIATION_STATUSES)[number], string> = {
  pending: "Pending",
  kas_confirmed: "KAS confirmed",
  stablecoin_settled: "Stablecoin settled",
  reconciled: "Reconciled",
};

class OpsError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

/** Same-origin fetch for /api/pay/* that keeps the route's own error message (including pay_unavailable). */
async function opsFetch<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: init.method ?? "GET",
      headers: init.body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new OpsError("Network error. Check your connection and try again.", 0);
  }
  const text = await response.text();
  if (!response.ok) {
    let message = "Request failed (HTTP " + response.status + ")";
    try {
      const parsed = JSON.parse(text) as { error?: unknown };
      if (typeof parsed.error === "string") message = parsed.error;
    } catch {
      /* keep generic */
    }
    throw new OpsError(message, response.status);
  }
  return JSON.parse(text) as T;
}

/** Display view only; Copy / Download use rawItemizedReceipt(detail) so the gateway object is exported verbatim. */
function receiptFor(order: PayOrder) {
  if (!hasItemizedReceipt(order)) return null;
  return buildItemizedReceipt({ ...order, status: "settled" });
}

function StatusTrack({ status }: { status: string }) {
  const step = reconciliationStep(status);
  return (
    <div className="min-w-0" data-testid="status-track" data-status={status}>
      <span className={"badge font-mono " + (step === 3 ? "border-emerald-800 bg-emerald-950/50 text-emerald-300" : step <= 0 ? "border-amber-800 bg-amber-950/50 text-amber-300" : "border-sky-800 bg-sky-950/50 text-sky-300")}>
        {step >= 0 ? STATUS_LABELS[RECONCILIATION_STATUSES[step]!] : status}
      </span>
      <ol className="mt-1.5 flex items-center gap-1" aria-label={"Reconciliation: " + status}>
        {RECONCILIATION_STATUSES.map((s, i) => (
          <li key={s} title={STATUS_LABELS[s]} className={"h-1.5 w-6 rounded-full " + (i <= step ? (step === 3 ? "bg-emerald-400" : "bg-kas-400") : "bg-zinc-800")}>
            <span className="sr-only">
              {STATUS_LABELS[s]}
              {i <= step ? " (done)" : ""}
            </span>
          </li>
        ))}
      </ol>
    </div>
  );
}

function Hash({ value, label }: { value: string | null | undefined; label: string }) {
  if (!value) return <span className="text-zinc-500">None</span>;
  return (
    <span className="inline-flex max-w-full items-center gap-1 font-mono text-xs text-zinc-300" title={value}>
      <span className="truncate">{shortHash(value, 6, 6)}</span>
      <CopyButton value={value} label="" className="px-1.5 py-1" />
      <span className="sr-only">{label}</span>
    </span>
  );
}

function Kpi({ label, value, testId }: { label: string; value: string; testId?: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950 p-3">
      <p className="text-xs text-zinc-500">{label}</p>
      <p className="mt-1 break-words font-mono text-sm text-zinc-100" data-testid={testId}>
        {value}
      </p>
    </div>
  );
}

const EXPORT_TRUNCATED_WARNING = "Export limited to 10,000 rows: narrow the date range or order filter for complete records.";

/** Remaining refundable amounts of an order: gross minus completed refunds, clamped at 0. */
function remainingRefundable(order: PayOrder): { usd: string; kas: string | null } {
  const gross = typeof order.amount_usd === "string" && /^\d+(?:\.\d{1,2})?$/.test(order.amount_usd) ? Math.round(Number(order.amount_usd) * 100) : null;
  const refunded = typeof order.refunded_usd === "string" && /^\d+(?:\.\d{1,2})?$/.test(order.refunded_usd) ? Math.round(Number(order.refunded_usd) * 100) : 0;
  const usd = gross === null ? "—" : "$" + (Math.max(0, gross - refunded) / 100).toFixed(2);
  let kas: string | null = null;
  const toSompi = (v: unknown) => (typeof v === "string" && /^\d{1,12}(?:\.\d{1,8})?$/.test(v) ? Math.round(Number(v) * 1e8) : null);
  const grossKas = toSompi(order.kas_amount);
  if (grossKas !== null) {
    const left = Math.max(0, grossKas - (toSompi(order.refunded_kas) ?? 0));
    kas = (left / 1e8).toFixed(8).replace(/\.?0+$/, "") + " KAS";
  }
  return { usd, kas };
}

/** Filename from a Content-Disposition header (quoted or bare), sanitised; null when absent. */
function fileNameFromDisposition(value: string | null): string | null {
  if (!value) return null;
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(value);
  if (!m || !m[1]) return null;
  let name = m[1].trim();
  try {
    name = decodeURIComponent(name);
  } catch {
    /* keep raw */
  }
  name = name.replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 120);
  return name || null;
}

function kasText(value: unknown): string {
  return typeof value === "string" && /^\d{1,12}(\.\d{1,8})?$/.test(value) ? value + " KAS" : "—";
}

type RefundStep = { kind: "form" } | { kind: "payout"; refund: CreatePayRefundResponse } | { kind: "done"; refund: PayRefund };

function RefundModal({ order, onClose, onCompleted }: { order: PayOrder; onClose: () => void; onCompleted: () => void }) {
  const defaultRecipient = (asset: RefundAsset): string => {
    const candidates = [order.customer_refund_address, order.payer_address].filter((v): v is string => typeof v === "string");
    return candidates.find((v) => isRefundRecipient(asset, v)) ?? "";
  };
  const [asset, setAsset] = useState<RefundAsset>("KAS");
  const [full, setFull] = useState(true);
  const [amount, setAmount] = useState("");
  const [recipient, setRecipient] = useState(() => defaultRecipient("KAS"));
  const [reason, setReason] = useState("");
  const [step, setStep] = useState<RefundStep>({ kind: "form" });
  const [txHash, setTxHash] = useState("");
  const [simulate, setSimulate] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sandboxOnlyRef = useRef(false);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  function chooseAsset(next: RefundAsset) {
    setAsset(next);
    setRecipient(defaultRecipient(next));
    setAmount("");
  }

  const amountOk = full || (asset === "KAS" ? /^(0|[1-9][0-9]{0,11})(\.[0-9]{1,8})?$/.test(amount) && /[1-9]/.test(amount) : /^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$/.test(amount) && /[1-9]/.test(amount));
  const recipientOk = recipient === "" || isRefundRecipient(asset, recipient.trim());

  async function submitRefund() {
    if (!amountOk || !recipientOk) return;
    setBusy(true);
    setError(null);
    const body: Record<string, string> = { asset };
    if (!full) body[asset === "KAS" ? "amount_kas" : "amount_usd"] = amount;
    if (recipient.trim()) body.recipient_address = recipient.trim();
    if (reason.trim()) body.reason = reason.trim();
    try {
      const refund = await opsFetch<CreatePayRefundResponse>("/api/pay/orders/" + encodeURIComponent(order.session_id) + "/refunds", { method: "POST", body });
      setStep({ kind: "payout", refund });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Refund could not be created.");
    } finally {
      setBusy(false);
    }
  }

  async function confirmPayout(refundId: string) {
    const hash = txHash.trim();
    if (!simulate && !sandboxOnlyRef.current && !isValidPayoutTxHash(hash)) {
      setError(IS_TESTNET ? "Paste the 64 hex KAS payout transaction hash, or use the TN10 sandbox simulation where it is offered." : "Paste the 64 hex KAS payout transaction hash.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const done = await opsFetch<PayRefund>("/api/pay/orders/" + encodeURIComponent(order.session_id) + "/refunds/" + encodeURIComponent(refundId) + "/confirm", {
        method: "POST",
        body: simulate || sandboxOnlyRef.current ? { sandbox_simulate: true } : { tx_hash: hash },
      });
      setStep({ kind: "done", refund: done });
      onCompleted();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Payout could not be confirmed.");
    } finally {
      setBusy(false);
    }
  }

  const payoutAsset = step.kind === "payout" ? (step.refund.asset ?? asset) : asset;
  // Simulated payouts exist on testnet-10 only; on mainnet every refund payout needs its L1 tx hash.
  const sandboxAllowedForPayout = IS_TESTNET && (order.demo === true || payoutAsset !== "KAS");
  const sandboxOnly = sandboxAllowedForPayout && payoutAsset !== "KAS";
  sandboxOnlyRef.current = sandboxOnly;

  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center bg-black/70 p-0 sm:items-center sm:p-4" onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div role="dialog" aria-modal="true" aria-labelledby="refund-title" className="card max-h-[92dvh] w-full max-w-lg overflow-y-auto overflow-x-hidden rounded-b-none p-4 sm:rounded-b-xl sm:p-5" data-testid="refund-modal">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h3 id="refund-title" className="text-lg font-medium text-zinc-100">
              Refund {order.order_id ?? shortHash(order.session_id, 8, 4)}
            </h3>
            <p className="text-xs text-zinc-500">Non custodial: KasGate never holds funds. You send the refund from your own wallet, then log its tx hash here.</p>
          </div>
          <button type="button" className="btn-ghost px-2 py-1.5" onClick={onClose} aria-label="Close refund dialog">
            <X className="h-4 w-4" aria-hidden />
          </button>
        </div>

        <div className="mt-3">
          <ErrorBanner message={error} />
        </div>

        {step.kind === "form" ? (
          <form
            className="mt-3 space-y-4"
            onSubmit={(e) => {
              e.preventDefault();
              void submitRefund();
            }}
          >
            <fieldset>
              <legend className="label">Refund asset</legend>
              <div className="inline-flex rounded-lg border border-zinc-800 bg-zinc-950 p-1" role="radiogroup" aria-label="Refund asset">
                {REFUND_ASSETS.map((a) => (
                  <button key={a} type="button" role="radio" aria-checked={asset === a} onClick={() => chooseAsset(a)} className={"rounded-md px-3 py-1.5 font-mono text-xs " + (asset === a ? "bg-zinc-800 text-zinc-100" : "text-zinc-400 hover:text-zinc-200")}>
                    {a}
                  </button>
                ))}
              </div>
            </fieldset>
            <fieldset>
              <legend className="label">Amount</legend>
              <div className="flex flex-wrap gap-4 text-sm text-zinc-300">
                <label className="inline-flex items-center gap-2">
                  <input type="radio" name="refund-kind" checked={full} onChange={() => setFull(true)} /> Full refund
                </label>
                <label className="inline-flex items-center gap-2">
                  <input type="radio" name="refund-kind" checked={!full} onChange={() => setFull(false)} /> Partial
                </label>
              </div>
              {!full ? (
                <div className="mt-2">
                  <label htmlFor="refund-amount" className="sr-only">
                    Refund amount
                  </label>
                  <input
                    id="refund-amount"
                    className="input w-full font-mono"
                    inputMode="decimal"
                    placeholder={asset === "KAS" ? "KAS amount, e.g. 12.5" : "USD amount, e.g. 9.99"}
                    value={amount}
                    onChange={(e) => setAmount(e.target.value.trim())}
                    aria-invalid={!amountOk}
                  />
                  <p className="mt-1 text-xs text-zinc-500">{asset === "KAS" ? "Sent as amount_kas (up to 8 decimals)." : "Sent as amount_usd, paid 1:1 in " + asset + "."}</p>
                </div>
              ) : (
                <p className="mt-1 text-xs text-zinc-500">
                  Refunds the remaining refundable balance of {remainingRefundable(order).usd}
                  {remainingRefundable(order).kas ? " (" + remainingRefundable(order).kas + ")" : ""}.
                </p>
              )}
            </fieldset>
            <div>
              <label htmlFor="refund-recipient" className="label">
                Customer recipient address
              </label>
              <input
                id="refund-recipient"
                className="input w-full font-mono text-xs"
                spellCheck={false}
                autoComplete="off"
                value={recipient}
                onChange={(e) => setRecipient(e.target.value)}
                aria-invalid={!recipientOk}
                placeholder={asset === "KAS" ? kaspaPayPrefix() + "…" : "0x… (EVM address)"}
              />
              <p className={"mt-1 text-xs " + (recipientOk ? "text-zinc-500" : "text-red-400")}>
                {recipientOk ? "Prefilled from the captured payer address; edit it if the customer asked for another." : asset === "KAS" ? "Enter a " + kaspaPayPrefix() + " address with a valid checksum." : "Enter an EVM 0x address (Base / BNB)."}
              </p>
            </div>
            <div>
              <label htmlFor="refund-reason" className="label">
                Reason (optional)
              </label>
              <input id="refund-reason" className="input w-full" maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} />
            </div>
            <div className="flex flex-wrap justify-end gap-2">
              <button type="button" className="btn-ghost" onClick={onClose}>
                Cancel
              </button>
              <button type="submit" className="btn-primary" disabled={busy || !amountOk || !recipientOk} data-testid="refund-submit">
                <Undo2 className="h-4 w-4" aria-hidden />
                {busy ? "Preparing…" : "Prepare refund payout"}
              </button>
            </div>
          </form>
        ) : null}

        {step.kind === "payout" ? (
          <div className="mt-3 space-y-3" data-testid="refund-payout">
            <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">{step.refund.status}</span>
            <p className="text-sm text-zinc-300">
              Send <span className="font-mono text-zinc-100">{(step.refund.asset ?? asset) === "KAS" && step.refund.refund_kas ? step.refund.refund_kas + " KAS" : formatUsd(step.refund.refund_usd ?? null) + " " + (step.refund.asset ?? asset)}</span> from your own wallet to the customer. KasGate does not
              custody or send it for you.
            </p>
            {safePayoutUri(step.refund.payout_uri) ? (
              <div className="flex flex-col items-center gap-3 rounded-lg border border-zinc-800 bg-zinc-950 p-3 sm:flex-row sm:items-start">
                <QrCode value={safePayoutUri(step.refund.payout_uri)!} label="Refund payout URI QR code" />
                <div className="min-w-0 flex-1 space-y-2">
                  <p className="text-xs text-zinc-500">Wallet payout URI</p>
                  <p className="break-all font-mono text-xs text-zinc-200" data-testid="payout-uri">
                    {safePayoutUri(step.refund.payout_uri)}
                  </p>
                  <CopyButton value={safePayoutUri(step.refund.payout_uri)!} label="Copy payout URI" />
                </div>
              </div>
            ) : (
              <p className="text-xs text-amber-300">The gateway returned no usable payout URI; send manually to the recipient below.</p>
            )}
            <dl className="space-y-1 text-xs">
              <div className="flex flex-wrap justify-between gap-2">
                <dt className="text-zinc-500">Recipient</dt>
                <dd className="break-all font-mono text-zinc-300">{step.refund.recipient_address}</dd>
              </div>
              <div className="flex flex-wrap justify-between gap-2">
                <dt className="text-zinc-500">Memo</dt>
                <dd className="flex min-w-0 items-center gap-2 break-all font-mono text-zinc-300" data-testid="payout-memo">
                  {step.refund.memo}
                  <CopyButton value={step.refund.memo} label="" className="px-1.5 py-1" />
                </dd>
              </div>
              <div className="flex flex-wrap justify-between gap-2">
                <dt className="text-zinc-500">Refund id</dt>
                <dd className="break-all font-mono text-zinc-300">{step.refund.refund_id}</dd>
              </div>
            </dl>
            <div className="space-y-2 border-t border-zinc-800 pt-3">
              {sandboxOnly ? (
                <p className="text-xs text-violet-300" data-testid="refund-sandbox-note">
                  TN10 sandbox: {step.refund.asset === "KAS" ? "demo order refunds" : "stablecoin refunds"} cannot be verified on L1, so the payout is simulated. No funds move.
                </p>
              ) : (
                <>
                  <label htmlFor="refund-txhash" className="label">
                    Payout transaction hash (KAS on L1)
                  </label>
                  <input
                    id="refund-txhash"
                    className="input w-full font-mono text-xs"
                    spellCheck={false}
                    autoComplete="off"
                    disabled={simulate}
                    value={txHash}
                    onChange={(e) => setTxHash(e.target.value.trim())}
                    placeholder="64 hex tx hash from your wallet"
                  />
                </>
              )}
              {sandboxAllowedForPayout ? (
                <label className="flex items-center gap-2 text-xs text-zinc-400">
                  <input type="checkbox" checked={simulate} disabled={sandboxOnly} onChange={(e) => setSimulate(e.target.checked)} data-testid="refund-simulate" /> TN10 sandbox: simulate the payout (no funds move)
                </label>
              ) : (
                <p className="text-xs text-zinc-500">Real KAS refunds are proven with the payout tx hash, which the gateway verifies on {NETWORK_LABEL} L1.</p>
              )}
              <div className="flex justify-end">
                <button type="button" className="btn-primary" disabled={busy} onClick={() => void confirmPayout(step.refund.refund_id)} data-testid="refund-confirm">
                  <ShieldCheck className="h-4 w-4" aria-hidden />
                  {busy ? "Confirming…" : "Log payout against the sale"}
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {step.kind === "done" ? (
          <div className="mt-3 space-y-3" data-testid="refund-done">
            <span className="badge border-emerald-800 bg-emerald-950/50 font-mono text-emerald-300">{step.refund.status}</span>
            <p className="text-sm text-zinc-300">Refund {step.refund.refund_id} is logged against the original sale.</p>
            {step.refund.refund_receipt ? (
              <div className="min-w-0">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <p className="text-xs text-zinc-500">Refund receipt</p>
                  <CopyButton value={itemizedReceiptJson(step.refund.refund_receipt)} label="Copy JSON" />
                </div>
                <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-zinc-800 bg-zinc-950 p-3 font-mono text-[11px] text-zinc-300">{itemizedReceiptJson(step.refund.refund_receipt)}</pre>
              </div>
            ) : null}
            <div className="flex justify-end">
              <button type="button" className="btn-primary" onClick={onClose}>
                Done
              </button>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}

function RefundList({ refunds }: { refunds: PayRefund[] }) {
  if (refunds.length === 0) return null;
  return (
    <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950 p-3">
      <h4 className="text-sm font-semibold text-zinc-100">Refunds</h4>
      <ul className="mt-2 space-y-2">
        {refunds.map((r) => (
          <li key={r.refund_id} className="flex min-w-0 flex-wrap items-center justify-between gap-2 text-xs">
            <span className="font-mono text-zinc-300">{r.refund_id}</span>
            <span className={"badge font-mono " + (r.status === "completed" ? "border-emerald-800 bg-emerald-950/50 text-emerald-300" : "border-amber-800 bg-amber-950/50 text-amber-300")}>{r.status}</span>
            <span className="font-mono text-zinc-400">{r.asset === "KAS" && r.refund_kas ? r.refund_kas + " KAS" : formatUsd(r.refund_usd ?? null) + " " + (r.asset ?? "")}</span>
            {r.tx_hash ? <Hash value={r.tx_hash} label="Refund payout tx hash" /> : null}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function PayOpsPanel({
  reloadKey,
  onUnauthorized,
  merchantName,
}: {
  reloadKey: number;
  onUnauthorized: () => void;
  merchantName?: string | null;
}) {
  const [status, setStatus] = useState("");
  const [orderId, setOrderId] = useState("");
  const [applied, setApplied] = useState<{ status: string; orderId: string }>({ status: "", orderId: "" });
  const [page, setPage] = useState(0);
  const [data, setData] = useState<PayOrdersPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [details, setDetails] = useState<Record<string, PayOrder>>({});
  const [refunding, setRefunding] = useState<PayOrder | null>(null);
  const [tick, setTick] = useState(0);
  const [range, setRange] = useState<DateRange>({ from: "", to: "" });
  const [exportAsset, setExportAsset] = useState<ExportAsset>("ALL");
  const [exportBusy, setExportBusy] = useState<"csv" | "json" | null>(null);
  const [exportTruncated, setExportTruncated] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);

  async function runExport(format: "csv" | "json") {
    setExportBusy(format);
    setExportError(null);
    try {
      const res = await fetch("/api/pay/export?format=" + format + (exportQuery ? "&" + exportQuery : ""), { credentials: "same-origin", cache: "no-store" });
      if (res.status === 401) {
        onUnauthorized();
        return;
      }
      if (!res.ok) {
        let message = "Export failed (HTTP " + res.status + ").";
        try {
          const parsed = JSON.parse(await res.text()) as { error?: unknown };
          if (typeof parsed.error === "string") message = parsed.error;
        } catch {
          /* keep generic */
        }
        setExportError(message);
        return;
      }
      const blob = await res.blob();
      let truncated = res.headers.get("x-kasgate-export-truncated") === "true";
      if (format === "json") {
        try {
          const parsed = JSON.parse(await blob.text()) as { truncated?: unknown };
          if (parsed && typeof parsed === "object" && parsed.truncated === true) truncated = true;
        } catch {
          /* header decides */
        }
      }
      setExportTruncated(truncated);
      const name = fileNameFromDisposition(res.headers.get("content-disposition")) ?? "kasgate-pay-orders." + format;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = name;
      a.rel = "noopener";
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch {
      setExportError("Network error: check your connection and try again.");
    } finally {
      setExportBusy(null);
    }
  }

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    const qs = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(page * PAGE_SIZE) });
    if (applied.status) qs.set("status", applied.status);
    if (applied.orderId) qs.set("order_id", applied.orderId);
    try {
      setData(await opsFetch<PayOrdersPage>("/api/pay/orders?" + qs.toString()));
    } catch (e) {
      if (e instanceof OpsError && e.status === 401) {
        onUnauthorized();
        return;
      }
      setError(e instanceof Error ? e.message : "Orders could not be loaded.");
    } finally {
      setLoading(false);
    }
  }, [applied, page, onUnauthorized]);

  useEffect(() => {
    void load();
  }, [load, reloadKey, tick]);

  async function toggle(order: PayOrder) {
    if (expanded === order.session_id) {
      setExpanded(null);
      return;
    }
    setExpanded(order.session_id);
    try {
      const full = await withPublicReceiptItemNames(
        await opsFetch<PayOrder>("/api/pay/orders/" + encodeURIComponent(order.session_id)),
      );
      setDetails((d) => ({ ...d, [order.session_id]: full }));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Order details could not be loaded.");
    }
  }

  const orderIdOk = orderId === "" || isValidOrderRef(orderId);
  const orders = data?.orders ?? [];
  const total = data?.total ?? 0;
  const summary = data?.summary ?? {};
  const exportQuery = useMemo(() => {
    const qs = new URLSearchParams();
    const from = range.from ? dayToIso(range.from) : null;
    const to = range.to ? dayToIso(range.to, true) : null;
    if (from) {
      qs.set("from", from);
      qs.set("from_ts", from);
    }
    if (to) {
      qs.set("to", to);
      qs.set("to_ts", to);
    }
    qs.set("asset", exportAsset);
    if (applied.status) qs.set("status", applied.status);
    if (applied.orderId) qs.set("order_id", applied.orderId);
    return qs.toString();
  }, [range, exportAsset, applied]);
  const rangeOk = (range.from === "" && range.to === "") || (range.from !== "" && range.to !== "" ? isValidRange(range) : true);

  return (
    <section className="space-y-4" aria-labelledby="payops-heading" data-testid="pay-ops-panel">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div className="min-w-0">
          <h2 id="payops-heading" className="flex items-center gap-2 text-lg font-medium text-zinc-100">
            <KasGateMark className="h-6 w-auto flex-none" />
            KasGate Pay operations
          </h2>
          <p className="text-xs text-zinc-500">{IS_TESTNET ? "Testnet-10" : "Mainnet"} checkouts: order matching, reconciliation, non custodial refunds and accounting exports.</p>
        </div>
        <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => setTick((t) => t + 1)} disabled={loading}>
          <RotateCcw className="h-3.5 w-3.5" aria-hidden />
          Reload orders
        </button>
      </div>

      <div className="grid grid-cols-2 gap-2 md:grid-cols-5" data-testid="pay-ops-kpis">
        <Kpi label="Orders" value={String(summary.order_count ?? total)} testId="kpi-orders" />
        <Kpi label="Gross" value={formatUsd(typeof summary.gross_usd === "string" ? summary.gross_usd : null)} />
        <Kpi label="Net settlement" value={kasText(summary.net_settlement_kas)} />
        <Kpi label="Platform fees" value={kasText(summary.platform_fee_kas)} />
        <Kpi label="Refunded" value={formatUsd(typeof summary.refunded_usd === "string" ? summary.refunded_usd : null)} />
      </div>
      {summary.by_reconciliation_status ? (
        <div className="flex flex-wrap gap-2 text-xs">
          {RECONCILIATION_STATUSES.map((s) => (
            <span key={s} className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400">
              {STATUS_LABELS[s]}: {summary.by_reconciliation_status?.[s] ?? 0}
            </span>
          ))}
        </div>
      ) : null}

      <form
        className="card flex flex-wrap items-end gap-3 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          if (!orderIdOk) return;
          setPage(0);
          setApplied({ status, orderId });
        }}
      >
        <div className="min-w-[160px] flex-1">
          <label htmlFor="payops-status" className="label">
            Reconciliation status
          </label>
          <select id="payops-status" className="input w-full" value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">All statuses</option>
            {RECONCILIATION_STATUSES.map((s) => (
              <option key={s} value={s}>
                {STATUS_LABELS[s]}
              </option>
            ))}
          </select>
        </div>
        <div className="min-w-[160px] flex-1">
          <label htmlFor="payops-order" className="label">
            Order ID
          </label>
          <input id="payops-order" className="input w-full font-mono" value={orderId} onChange={(e) => setOrderId(e.target.value.trim())} placeholder="ORD-1001" aria-invalid={!orderIdOk} />
        </div>
        <button type="submit" className="btn-primary" disabled={!orderIdOk}>
          <Search className="h-4 w-4" aria-hidden />
          Filter
        </button>
      </form>

      <ErrorBanner message={error} />
      {loading && !data ? <Spinner label="Loading Pay orders…" /> : null}

      {data ? (
        <div className="card [container-type:inline-size] min-w-0 overflow-x-auto">
          <table className="w-full min-w-[760px] text-left text-sm" data-testid="pay-orders-table">
            <thead className="border-b border-zinc-800 text-xs uppercase tracking-wide text-zinc-500">
              <tr>
                <th className="px-3 py-2 font-medium">Order / invoice</th>
                <th className="px-3 py-2 font-medium">Status</th>
                <th className="px-3 py-2 font-medium">Amount</th>
                <th className="px-3 py-2 font-medium">L1 KAS txId</th>
                <th className="px-3 py-2 font-medium">1:1 settlement hash</th>
                <th className="px-3 py-2 font-medium">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {orders.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-6 text-center text-sm text-zinc-500">
                    No KasGate Pay orders match these filters yet.
                  </td>
                </tr>
              ) : null}
              {orders.map((order) => {
                const open = expanded === order.session_id;
                const detail = details[order.session_id] ?? order;
                const receipt = open ? receiptFor(detail) : null;
                const signedReceiptPath = payOrderSignedReceiptHref(detail);
                const explorerUrl = kaspaTxExplorerUrl(order.kas_tx_id);
                const payoutExplorerUrl = buildPayoutExplorerUrl(detail.settlement_tx_hash, detail.settlement_chain);
                const settled = isOrderSettled(detail);
                const unifiedReceipt = settled ? fromPayOrder(detail, merchantName) : null;
                return [
                  <tr key={order.session_id} className="border-b border-zinc-900 align-top" data-testid="pay-order-row" data-session={order.session_id}>
                    <td className="px-3 py-3">
                      <p className="font-mono text-xs text-zinc-100">{order.order_id ?? "None"}</p>
                      <p className="font-mono text-[11px] text-zinc-500">{order.invoice_id ?? "no invoice"}</p>
                      <p className="text-[11px] text-zinc-600">{formatDateTime(order.created_at ?? null)}</p>
                    </td>
                    <td className="px-3 py-3">
                      <StatusTrack status={String(order.reconciliation_status)} />
                    </td>
                    <td className="px-3 py-3">
                      <p className="font-mono text-xs text-zinc-100">{formatUsd(order.amount_usd ?? null)}</p>
                      <p className="font-mono text-[11px] text-zinc-500">{kasText(order.kas_amount)}</p>
                      {order.refunded_usd && /[1-9]/.test(order.refunded_usd) ? <p className="font-mono text-[11px] text-amber-400">refunded {formatUsd(order.refunded_usd)}</p> : null}
                    </td>
                    <td className="px-3 py-3">
                      <Hash value={order.kas_tx_id} label="L1 KAS transaction id" />
                    </td>
                    <td className="px-3 py-3">
                      <Hash value={order.settlement_tx_hash} label="Settlement tx hash" />
                      {order.settlement_asset ? <p className="mt-1 font-mono text-[11px] text-zinc-500">{order.settlement_asset + " · " + (order.settlement_chain ?? "")}</p> : null}
                    </td>
                    <td className="px-3 py-3">
                      <div className="flex flex-wrap justify-end gap-2">
                        {signedReceiptPath ? (
                          <a
                            href={GATEWAY_PUBLIC_URL + signedReceiptPath}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="btn-secondary px-2.5 py-1.5 text-xs"
                            data-testid="row-signed-receipt"
                          >
                            <FileCheck2 className="h-3.5 w-3.5" aria-hidden />
                            Signed Receipt
                          </a>
                        ) : null}
                        {explorerUrl ? (
                          <a
                            href={explorerUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="btn-secondary px-2.5 py-1.5 text-xs"
                            data-testid="row-kaspa-explorer"
                          >
                            <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                            Kaspa Explorer
                          </a>
                        ) : null}
                        {payoutExplorerUrl ? (
                          <a
                            href={payoutExplorerUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="btn-secondary px-2.5 py-1.5 text-xs"
                            data-testid="row-payout-explorer"
                          >
                            <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                            {payoutExplorerLabel(detail.settlement_chain)}
                          </a>
                        ) : null}
                        {unifiedReceipt && isValidPaySessionId(order.session_id) ? (
                          <>
                            <button
                              type="button"
                              className="btn-secondary px-2.5 py-1.5 text-xs"
                              onClick={() => void downloadBuyerTaxReceiptCsv(unifiedReceipt)}
                              data-testid="row-tax-csv"
                            >
                              <Download className="h-3.5 w-3.5" aria-hidden />
                              {BUYER_RECEIPT_COPY.taxCsvShort}
                            </button>
                            <a
                              href={"/pay/receipt/" + encodeURIComponent(order.session_id) + "?print=1"}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="btn-secondary px-2.5 py-1.5 text-xs"
                              data-testid="row-print-pdf"
                            >
                              <Printer className="h-3.5 w-3.5" aria-hidden />
                              {BUYER_RECEIPT_COPY.printOrSavePdf}
                            </a>
                          </>
                        ) : null}
                        <button type="button" className="btn-secondary px-2.5 py-1.5 text-xs" aria-expanded={open} onClick={() => void toggle(order)} data-testid="toggle-receipt">
                          <ChevronDown className={"h-3.5 w-3.5 transition " + (open ? "rotate-180" : "")} aria-hidden />
                          Details
                        </button>
                        {isRefundable(order) ? (
                          <button type="button" className="btn-secondary px-2.5 py-1.5 text-xs" onClick={() => setRefunding(detail)} data-testid="open-refund">
                            <Undo2 className="h-3.5 w-3.5" aria-hidden />
                            Refund
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>,
                  open ? (
                    <tr key={order.session_id + "-detail"} className="border-b border-zinc-900">
                      <td colSpan={6} className="px-3 pb-4">
                        {/* Pinned to the visible part of the horizontally scrolling table, so details fit a phone screen. */}
                        <div className="sticky left-3 w-[calc(100cqw-1.5rem)] min-w-0 max-w-full space-y-3" data-testid="order-details">
                        {unifiedReceipt ? (
                          <BuyerTaxReceipt receipt={unifiedReceipt} compact testId="order-unified-audit" />
                        ) : null}
                        {receipt ? (
                          <ItemizedReceipt receipt={receipt} raw={rawItemizedReceipt(detail)} title="Itemized cryptographic receipt" testId="order-receipt" />
                        ) : (
                          <p className="text-xs text-zinc-500" data-testid="order-receipt-pending">
                            {hasItemizedReceipt(detail) ? "Receipt not available yet." : "No itemized receipt yet: this order is still pending."}
                          </p>
                        )}
                        <RefundList refunds={Array.isArray(detail.refunds) ? detail.refunds : []} />
                        </div>
                      </td>
                    </tr>
                  ) : null,
                ];
              })}
            </tbody>
          </table>
        </div>
      ) : null}

      {data ? (
        <div className="flex items-center justify-end gap-2">
          <button type="button" className="btn-secondary px-2 py-1.5" onClick={() => setPage((p) => Math.max(0, p - 1))} disabled={page === 0 || loading} aria-label="Previous page of orders">
            <ChevronLeft className="h-4 w-4" aria-hidden />
          </button>
          <span className="font-mono text-xs text-zinc-400">
            page {page + 1} · {total} orders
          </span>
          <button type="button" className="btn-secondary px-2 py-1.5" onClick={() => setPage((p) => p + 1)} disabled={(page + 1) * PAGE_SIZE >= total || loading} aria-label="Next page of orders">
            <ChevronRight className="h-4 w-4" aria-hidden />
          </button>
        </div>
      ) : null}

      <div className="card flex flex-wrap items-end gap-3 p-4" data-testid="pay-export">
        <div className="min-w-[200px] flex-1">
          <h3 className="text-sm font-medium text-zinc-100">Accounting & tax export</h3>
          <p className="text-xs text-zinc-500">Optional UTC date range; uses the status and order ID filters above. One row per order with line items, fees, refunds and hashes. CSV is recommended for very large exports.</p>
        </div>
        <div>
          <label htmlFor="payops-from" className="label">
            From
          </label>
          <input id="payops-from" type="date" className="input" value={range.from} max={range.to || undefined} onChange={(e) => setRange((r) => ({ ...r, from: e.target.value }))} />
        </div>
        <div>
          <label htmlFor="payops-to" className="label">
            To
          </label>
          <input id="payops-to" type="date" className="input" value={range.to} min={range.from || undefined} onChange={(e) => setRange((r) => ({ ...r, to: e.target.value }))} />
        </div>
        <div>
          <label htmlFor="payops-asset" className="label">
            Settlement asset
          </label>
          <select id="payops-asset" className="input" value={exportAsset} onChange={(e) => setExportAsset(e.target.value as ExportAsset)} data-testid="export-asset">
            {EXPORT_ASSETS.map((a) => (
              <option key={a} value={a}>
                {a === "ALL" ? "All assets" : a}
              </option>
            ))}
          </select>
        </div>
        {(["csv", "json"] as const).map((format) => (
          <button key={format} type="button" className="btn-secondary" disabled={!rangeOk || exportBusy !== null} onClick={() => void runExport(format)} data-testid={"export-" + format}>
            <Download className="h-4 w-4" aria-hidden />
            {exportBusy === format ? "Exporting…" : "Export " + format.toUpperCase()}
          </button>
        ))}
      </div>

      {exportTruncated ? (
        <p className="-mt-3 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-200" role="alert" data-testid="export-truncated">
          {EXPORT_TRUNCATED_WARNING}
        </p>
      ) : null}
      {exportError ? (
        <p className="-mt-3 text-sm text-red-400" role="alert" data-testid="export-error">
          {exportError}
        </p>
      ) : null}

      {refunding ? (
        <RefundModal
          order={refunding}
          onClose={() => setRefunding(null)}
          onCompleted={() => {
            const id = refunding.session_id;
            setTick((t) => t + 1);
            void opsFetch<PayOrder>("/api/pay/orders/" + encodeURIComponent(id))
              .then((full) => withPublicReceiptItemNames(full))
          .then((full) => setDetails((d) => ({ ...d, [id]: full })))
              .catch(() => undefined);
          }}
        />
      ) : null}
    </section>
  );
}
