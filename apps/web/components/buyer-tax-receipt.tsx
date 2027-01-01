"use client";

import { CheckCircle2, Download, ExternalLink, FileCheck2, KeyRound, Printer, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { formatFiatDisplay } from "@/lib/fiat-currency";
import {
  BUYER_RECEIPT_COPY,
  downloadBuyerTaxReceiptCsv,
  formatChainDisplayName,
  formatKasAmount,
  formatLockedRate,
  formatReceiptNetwork,
  formatUsdAmount,
  formatUtcTimestamp,
  isValidPaySessionId,
  payoutExplorerLabel,
  type BuyerTaxReceipt as BuyerTaxReceiptData,
} from "@/lib/buyer-receipt";
import { CopyButton } from "./copy-button";
import { KasGateHexagonLogo } from "./kasgate-hexagon-logo";
import { KaspaLogo } from "./kaspa-logo";

export interface BuyerTaxReceiptProps {
  receipt: BuyerTaxReceiptData;
  isDedicatedPage?: boolean;
  compact?: boolean;
  testId?: string;
}

function statusBadgeLabel(status: string): string {
  const s = status.trim().toLowerCase();
  if (s === "reconciled") return "Reconciled";
  if (s === "stablecoin_settled") return "Settled";
  if (s === "kas_confirmed" || s === "confirmed") return "Confirmed";
  if (s === "settled") return "Settled";
  return "Settled";
}

function shortSignature(sig: string): string {
  if (sig.length <= 28) return sig;
  return sig.slice(0, 14) + "..." + sig.slice(-12);
}

export function BuyerTaxReceipt({
  receipt,
  isDedicatedPage = false,
  compact = false,
  testId = "buyer-tax-receipt",
}: BuyerTaxReceiptProps) {
  const [downloadingCsv, setDownloadingCsv] = useState(false);

  async function handleDownloadCsv() {
    setDownloadingCsv(true);
    try {
      await downloadBuyerTaxReceiptCsv(receipt);
    } finally {
      setDownloadingCsv(false);
    }
  }

  function handlePrint() {
    if (typeof window !== "undefined") {
      window.print();
    }
  }

  const canOpenReceiptPage = !isDedicatedPage && isValidPaySessionId(receipt.session_id);
  const receiptPageHref = "/pay/receipt/" + encodeURIComponent(receipt.session_id);
  const kaspaTx = receipt.kaspa_input_tx;
  const payoutTx = receipt.payout_tx?.asset.toUpperCase() === "KAS" ? null : receipt.payout_tx;
  const legacyKasPayout = receipt.payout_tx && !payoutTx
    ? { txid: receipt.payout_tx.tx_hash, explorer_url: receipt.payout_tx.explorer_url }
    : null;
  const directSettlementTx =
    receipt.direct_kas_settlement_tx ??
    legacyKasPayout ??
    (receipt.settlement_asset?.toUpperCase() === "KAS" ? kaspaTx : null);
  const signed = receipt.signed_receipt;
  const hasFeeOrNet =
    Boolean(receipt.net_settlement_kas) ||
    Boolean(receipt.net_settlement_usd) ||
    Boolean(receipt.platform_fee_kas) ||
    Boolean(receipt.platform_fee_usd);

  return (
    <article
      className={
        "buyer-tax-receipt card min-w-0 space-y-5 border-emerald-500/25 bg-[#10191a]/95 text-left " +
        (compact ? "p-4" : "p-4 sm:p-6")
      }
      data-testid={testId}
      data-buyer-tax-receipt=""
    >
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-zinc-800/90 pb-4">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <KasGateHexagonLogo preserveCheckoutMark legacyClassName="h-5 w-auto flex-none" />
            <KaspaLogo className="h-4 w-4 flex-none" />
            <h2 className="text-base font-semibold text-zinc-100">{BUYER_RECEIPT_COPY.cardTitle}</h2>
          </div>
          <p className="text-xs text-zinc-400">{BUYER_RECEIPT_COPY.cardSubtitle}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/35 bg-emerald-500/10 px-2.5 py-1 text-xs font-medium text-emerald-300">
            <CheckCircle2 className="h-3.5 w-3.5 flex-none" aria-hidden />
            {statusBadgeLabel(receipt.status)}
          </span>
          <span className="inline-flex items-center gap-1.5 rounded-full border border-zinc-800 bg-zinc-900 px-2.5 py-1 text-xs text-zinc-300">
            {formatReceiptNetwork(receipt.network)}
          </span>
        </div>
      </header>

      <div className="print-hidden flex flex-wrap items-center gap-2" data-testid="receipt-action-bar">
        <button
          type="button"
          className="btn-primary px-3.5 py-2 text-xs sm:text-sm"
          onClick={() => void handleDownloadCsv()}
          disabled={downloadingCsv}
          data-testid="receipt-download-csv"
        >
          <Download className="h-4 w-4 flex-none" aria-hidden />
          {downloadingCsv ? BUYER_RECEIPT_COPY.downloadingCsv : BUYER_RECEIPT_COPY.downloadCsv}
        </button>
        <button
          type="button"
          className="btn-secondary px-3.5 py-2 text-xs sm:text-sm"
          onClick={handlePrint}
          data-testid="receipt-print-pdf"
        >
          <Printer className="h-4 w-4 flex-none" aria-hidden />
          {BUYER_RECEIPT_COPY.printOrSavePdf}
        </button>
        {canOpenReceiptPage ? (
          <Link
            href={receiptPageHref}
            className="btn-secondary px-3.5 py-2 text-xs sm:text-sm"
            data-testid="receipt-open-link"
          >
            <ExternalLink className="h-4 w-4 flex-none" aria-hidden />
            {BUYER_RECEIPT_COPY.openReceiptLink}
          </Link>
        ) : null}
      </div>

      <section className="grid grid-cols-1 gap-3 sm:grid-cols-2" aria-label="Order metadata">
        <div className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-500">
            {BUYER_RECEIPT_COPY.orderIdLabel}
          </p>
          <div className="mt-1 flex min-w-0 flex-col items-start gap-1.5">
            <p className="min-w-0 break-all font-mono text-xs text-zinc-100" data-testid="receipt-order-id">
              {receipt.order_id ?? BUYER_RECEIPT_COPY.notAvailable}
            </p>
            {receipt.order_id ? (
              <span className="print-hidden flex-none">
                <CopyButton value={receipt.order_id} label="Copy Order ID" />
              </span>
            ) : null}
          </div>
        </div>

        <div className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-500">
            {BUYER_RECEIPT_COPY.sessionIdLabel}
          </p>
          <div className="mt-1 flex min-w-0 flex-col items-start gap-1.5">
            <p className="min-w-0 break-all font-mono text-xs text-zinc-100" data-testid="receipt-session-id">
              {receipt.session_id}
            </p>
            <span className="print-hidden flex-none">
              <CopyButton value={receipt.session_id} label="Copy Session ID" />
            </span>
          </div>
        </div>

        <div className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-500">
            {BUYER_RECEIPT_COPY.receiptIdLabel}
          </p>
          <div className="mt-1 flex min-w-0 flex-col items-start gap-1.5">
            <p className="min-w-0 break-all font-mono text-xs text-zinc-100" data-testid="receipt-id">
              {receipt.receipt_id ?? BUYER_RECEIPT_COPY.notAvailable}
            </p>
            {receipt.receipt_id ? (
              <span className="print-hidden flex-none">
                <CopyButton value={receipt.receipt_id} label="Copy Receipt ID" />
              </span>
            ) : null}
          </div>
        </div>

        <div className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-500">
            {BUYER_RECEIPT_COPY.merchantLabel}
          </p>
          <p className="mt-1 break-words text-xs font-medium text-zinc-100" data-testid="receipt-merchant-name">
            {receipt.merchant_name}
          </p>
        </div>

        <div className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-500">
            {BUYER_RECEIPT_COPY.settledAtLabel}
          </p>
          <p className="mt-1 font-mono text-xs text-zinc-100" data-testid="receipt-settled-at">
            {formatUtcTimestamp(receipt.settled_at ?? receipt.created_at)}
          </p>
        </div>

        <div className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-500">
            {BUYER_RECEIPT_COPY.networkLabel}
          </p>
          <p className="mt-1 text-xs font-medium text-zinc-100" data-testid="receipt-network">
            {formatReceiptNetwork(receipt.network)}
          </p>
        </div>
      </section>

      <section
        className="grid grid-cols-1 gap-3 rounded-xl border border-emerald-500/20 bg-emerald-950/20 p-3.5 sm:grid-cols-3"
        aria-label="Payment valuation"
      >
        <div className="min-w-0">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-400">
            {receipt.fiat_currency && receipt.fiat_currency.toUpperCase() !== "USD" && receipt.fiat_amount
              ? "Total paid (" + receipt.fiat_currency.toUpperCase() + ")"
              : BUYER_RECEIPT_COPY.totalPaidUsdLabel}
          </p>
          <p className="mt-1 font-mono text-lg font-semibold text-zinc-100" data-testid="receipt-amount-usd">
            {receipt.fiat_currency && receipt.fiat_currency.toUpperCase() !== "USD" && receipt.fiat_amount
              ? formatFiatDisplay(receipt.fiat_amount, receipt.fiat_currency)
              : formatUsdAmount(receipt.amount_usd)}
          </p>
          {receipt.fiat_currency && receipt.fiat_currency.toUpperCase() !== "USD" && receipt.fiat_amount && receipt.amount_usd ? (
            <p className="mt-0.5 font-mono text-xs text-zinc-400" data-testid="receipt-amount-usd-equiv">
              {formatUsdAmount(receipt.amount_usd)} USD
            </p>
          ) : null}
        </div>
        <div className="min-w-0">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-400">
            {BUYER_RECEIPT_COPY.paidKasLabel}
          </p>
          <p className="mt-1 font-mono text-lg font-semibold text-emerald-300" data-testid="receipt-kas-amount">
            {formatKasAmount(receipt.kas_amount, receipt.gross_sompi)}
          </p>
        </div>
        <div className="min-w-0">
          <p className="text-[11px] font-medium uppercase tracking-wider text-zinc-400">
            {BUYER_RECEIPT_COPY.lockedRateLabel}
          </p>
          <p className="mt-1 font-mono text-sm font-medium text-zinc-200" data-testid="receipt-locked-rate">
            {formatLockedRate(receipt.kas_usd_rate)}
          </p>
          {receipt.fiat_currency && receipt.fiat_currency.toUpperCase() !== "USD" && receipt.usd_fiat_rate && Number.isFinite(Number(receipt.usd_fiat_rate)) ? (
            <p className="mt-0.5 font-mono text-xs text-zinc-400" data-testid="receipt-usd-fiat-rate">
              1 {receipt.fiat_currency.toUpperCase()} = {"$" + Number(receipt.usd_fiat_rate).toFixed(4)} USD
            </p>
          ) : null}
        </div>
        {hasFeeOrNet ? (
          <div className="grid grid-cols-1 gap-2 border-t border-emerald-500/15 pt-3 sm:col-span-3 sm:grid-cols-2">
            <div className="min-w-0">
              <p className="text-[11px] uppercase tracking-wider text-zinc-400">
                {BUYER_RECEIPT_COPY.platformFeeLabel}
              </p>
              <p className="mt-0.5 font-mono text-xs text-zinc-200">
                {receipt.platform_fee_kas ? formatKasAmount(receipt.platform_fee_kas, receipt.platform_fee_sompi) : BUYER_RECEIPT_COPY.notAvailable}
                {receipt.platform_fee_usd ? " (" + formatUsdAmount(receipt.platform_fee_usd) + ")" : ""}
              </p>
            </div>
            <div className="min-w-0">
              <p className="text-[11px] uppercase tracking-wider text-zinc-400">
                {BUYER_RECEIPT_COPY.netSettlementLabel}
              </p>
              <p className="mt-0.5 font-mono text-xs text-zinc-200">
                {receipt.net_settlement_kas
                  ? formatKasAmount(receipt.net_settlement_kas, receipt.net_settlement_sompi)
                  : BUYER_RECEIPT_COPY.notAvailable}
                {receipt.net_settlement_usd ? " (" + formatUsdAmount(receipt.net_settlement_usd) + ")" : ""}
              </p>
            </div>
          </div>
        ) : null}
      </section>

      <section className="space-y-2" aria-label="Tax line items">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-400">
          {BUYER_RECEIPT_COPY.lineItemsHeading}
        </h3>
        <div className="min-w-0 overflow-x-auto rounded-lg border border-zinc-800/80 bg-zinc-950/60">
          <table className="w-full text-left text-xs" data-testid="receipt-line-items-table">
            <thead className="border-b border-zinc-800 text-[11px] uppercase tracking-wider text-zinc-500">
              <tr>
                <th className="px-3 py-2 font-medium">{BUYER_RECEIPT_COPY.itemCol}</th>
                <th className="px-3 py-2 text-right font-medium">{BUYER_RECEIPT_COPY.qtyCol}</th>
                <th className="px-3 py-2 text-right font-medium">{BUYER_RECEIPT_COPY.unitUsdCol}</th>
                <th className="px-3 py-2 text-right font-medium">{BUYER_RECEIPT_COPY.totalUsdCol}</th>
              </tr>
            </thead>
            <tbody>
              {receipt.line_items.map((item, idx) => (
                <tr key={item.name + String(idx)} className="border-b border-zinc-900 last:border-b-0">
                  <td className="px-3 py-2.5 text-zinc-100">
                    <p className="font-medium">{item.name}</p>
                    {item.sku ? <p className="font-mono text-[11px] text-zinc-500">SKU {item.sku}</p> : null}
                  </td>
                  <td className="px-3 py-2.5 text-right font-mono text-zinc-300">{item.quantity}</td>
                  <td className="px-3 py-2.5 text-right font-mono text-zinc-300">
                    {formatUsdAmount(item.unit_price_usd)}
                  </td>
                  <td className="px-3 py-2.5 text-right font-mono font-medium text-zinc-100">
                    {formatUsdAmount(item.total_usd)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="grid grid-cols-1 gap-3 sm:grid-cols-2" aria-label="Blockchain transactions">
        <div className="min-w-0 space-y-2 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3.5" data-testid="receipt-kaspa-tx">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-300">
              {BUYER_RECEIPT_COPY.kaspaInputHeading}
            </h3>
            <span className="rounded-full border border-teal-500/30 bg-teal-500/10 px-2 py-0.5 font-mono text-[11px] text-teal-300">
              KAS
            </span>
          </div>
          {kaspaTx ? (
            <>
              <p className="break-all font-mono text-xs text-zinc-200">{kaspaTx.txid}</p>
              <div className="print-hidden flex flex-wrap items-center gap-2 pt-1">
                <CopyButton value={kaspaTx.txid} label="Copy Kaspa hash" />
                {kaspaTx.explorer_url ? (
                  <a
                    href={kaspaTx.explorer_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-secondary px-2.5 py-1 text-xs"
                    data-testid="receipt-kaspa-explorer-link"
                  >
                    <ExternalLink className="h-3.5 w-3.5 flex-none" aria-hidden />
                    {BUYER_RECEIPT_COPY.viewKaspaExplorer}
                  </a>
                ) : null}
              </div>
            </>
          ) : (
            <p className="text-xs text-zinc-500">{BUYER_RECEIPT_COPY.notAvailable}</p>
          )}
        </div>

        <div className="min-w-0 space-y-2 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3.5" data-testid="receipt-payout-tx">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-300">
              {payoutTx ? BUYER_RECEIPT_COPY.payoutHeading : BUYER_RECEIPT_COPY.settlementHeading}
            </h3>
            {payoutTx ? (
              <span className="whitespace-nowrap rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 font-mono text-[11px] text-emerald-300">
                {payoutTx.asset} on {formatChainDisplayName(payoutTx.chain)}
              </span>
            ) : (
              <span className="rounded-full border border-zinc-700 bg-zinc-900 px-2 py-0.5 font-mono text-[11px] text-zinc-300">
                {receipt.settlement_asset}
              </span>
            )}
          </div>
          {payoutTx ? (
            <>
              <p className="break-all font-mono text-xs text-zinc-200">{payoutTx.tx_hash}</p>
              <div className="print-hidden flex flex-wrap items-center gap-2 pt-1">
                <CopyButton value={payoutTx.tx_hash} label="Copy payout hash" />
                {payoutTx.explorer_url ? (
                  <a
                    href={payoutTx.explorer_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-secondary px-2.5 py-1 text-xs"
                    data-testid="receipt-payout-explorer-link"
                  >
                    <ExternalLink className="h-3.5 w-3.5 flex-none" aria-hidden />
                    {payoutExplorerLabel(payoutTx.chain)}
                  </a>
                ) : null}
              </div>
            </>
          ) : (
            <div className="space-y-1">
              <p className="text-xs font-medium text-emerald-300" data-testid="receipt-direct-kas">
                {BUYER_RECEIPT_COPY.directKasLabel}
              </p>
              <p className="text-xs text-zinc-400">{BUYER_RECEIPT_COPY.directKasNote}</p>
              {directSettlementTx ? (
                <>
                  <p className="break-all font-mono text-xs text-zinc-200" data-testid="receipt-direct-kas-txid">
                    {directSettlementTx.txid}
                  </p>
                  <div className="print-hidden flex flex-wrap items-center gap-2 pt-1">
                    <CopyButton value={directSettlementTx.txid} label="Copy Kaspa settlement hash" />
                    {directSettlementTx.explorer_url ? (
                      <a
                        href={directSettlementTx.explorer_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn-secondary px-2.5 py-1 text-xs"
                      >
                        <ExternalLink className="h-3.5 w-3.5 flex-none" aria-hidden />
                        {BUYER_RECEIPT_COPY.viewKaspaExplorer}
                      </a>
                    ) : null}
                  </div>
                </>
              ) : null}
            </div>
          )}
        </div>
      </section>

      {receipt.refund_summary ? (
        <section
          className="min-w-0 space-y-3 rounded-lg border border-amber-500/25 bg-zinc-950/70 p-3.5"
          aria-label="Refund status"
          data-testid="receipt-refunds"
          data-refund-status={receipt.refund_summary.status}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-300">{BUYER_RECEIPT_COPY.refundHeading}</h3>
            <span
              className="rounded-full border border-amber-500/35 bg-amber-500/10 px-2 py-0.5 text-[11px] font-medium text-amber-300"
              data-testid="receipt-refund-status"
            >
              {receipt.refund_summary.status === "full" ? BUYER_RECEIPT_COPY.refundedFull : BUYER_RECEIPT_COPY.refundedPartial}
            </span>
          </div>
          {receipt.refund_summary.totals.length > 0 ? (
            <p className="text-xs text-zinc-400">
              {BUYER_RECEIPT_COPY.refundedAmountLabel}:{" "}
              <span className="font-mono font-medium text-zinc-100" data-testid="receipt-refund-total">
                {receipt.refund_summary.totals.map((total) => total.amount_display).join(", ")}
              </span>
            </p>
          ) : null}
          {receipt.refund_summary.refunds.length > 0 ? (
            <ul className="space-y-2">
              {receipt.refund_summary.refunds.map((refund, index) => (
                <li
                  key={refund.refund_id ?? refund.txid ?? String(index)}
                  className="min-w-0 space-y-1 rounded-md border border-zinc-800/70 bg-zinc-900/50 p-2.5"
                  data-testid="receipt-refund-row"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="text-zinc-400">{BUYER_RECEIPT_COPY.refundedAmountLabel}</span>
                    <span className="font-mono font-medium text-zinc-100" data-testid="receipt-refund-amount">
                      {refund.amount_display}
                    </span>
                  </div>
                  {refund.completed_at ? (
                    <p className="text-[11px] text-zinc-500">{formatUtcTimestamp(refund.completed_at)}</p>
                  ) : null}
                  <p className="text-xs text-zinc-400">{BUYER_RECEIPT_COPY.refundTxLabel}</p>
                  {refund.txid ? (
                    <>
                      {refund.explorer_url ? (
                        <a
                          href={refund.explorer_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="receipt-refund-link block break-all font-mono text-xs text-teal-300 underline-offset-2 hover:underline"
                          data-testid="receipt-refund-txid"
                        >
                          {refund.txid}
                        </a>
                      ) : (
                        <p className="break-all font-mono text-xs text-zinc-200" data-testid="receipt-refund-txid">
                          {refund.txid}
                        </p>
                      )}
                      <div className="print-hidden flex flex-wrap items-center gap-2 pt-1">
                        <CopyButton value={refund.txid} label="Copy refund hash" />
                        {refund.explorer_url ? (
                          <a
                            href={refund.explorer_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="btn-secondary px-2.5 py-1 text-xs"
                            data-testid="receipt-refund-explorer-link"
                          >
                            <ExternalLink className="h-3.5 w-3.5 flex-none" aria-hidden />
                            {refund.asset === "KAS" ? BUYER_RECEIPT_COPY.viewKaspaExplorer : payoutExplorerLabel(refund.chain)}
                          </a>
                        ) : null}
                      </div>
                    </>
                  ) : (
                    <p className="text-xs text-zinc-500">{BUYER_RECEIPT_COPY.notAvailable}</p>
                  )}
                </li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : null}

      <section
        className="min-w-0 space-y-3 rounded-lg border border-zinc-800/80 bg-zinc-950/70 p-3.5"
        aria-label="Signed receipt verification"
        data-testid="receipt-signed-verification"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 flex-none text-emerald-400" aria-hidden />
            <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-200">
              {BUYER_RECEIPT_COPY.signedReceiptHeading}
            </h3>
          </div>
          <span
            className={
              signed.signed
                ? "inline-flex items-center gap-1 rounded-full border border-emerald-500/35 bg-emerald-500/10 px-2.5 py-0.5 text-xs font-medium text-emerald-300"
                : "inline-flex items-center gap-1 rounded-full border border-zinc-700 bg-zinc-900 px-2.5 py-0.5 text-xs font-medium text-zinc-400"
            }
            data-testid="receipt-signed-status"
          >
            {signed.signed ? BUYER_RECEIPT_COPY.verifiedBadge : BUYER_RECEIPT_COPY.notAvailable}
          </span>
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <div className="min-w-0">
            <p className="text-[11px] uppercase tracking-wider text-zinc-500">{BUYER_RECEIPT_COPY.keyIdLabel}</p>
            <p className="mt-0.5 break-all font-mono text-xs text-zinc-200" data-testid="receipt-key-id">
              {signed.key_id ?? BUYER_RECEIPT_COPY.notAvailable}
            </p>
          </div>
          <div className="min-w-0">
            <p className="text-[11px] uppercase tracking-wider text-zinc-500">{BUYER_RECEIPT_COPY.signatureLabel}</p>
            <div className="mt-0.5 flex min-w-0 flex-col items-start gap-1.5">
              <p className="min-w-0 break-all font-mono text-xs text-zinc-200" data-testid="receipt-signature">
                {signed.signature ? shortSignature(signed.signature) : BUYER_RECEIPT_COPY.notAvailable}
              </p>
              {signed.signature ? (
                <span className="print-hidden flex-none">
                  <CopyButton value={signed.signature} label="Copy signature" />
                </span>
              ) : null}
            </div>
          </div>
        </div>

        <div className="print-hidden flex flex-wrap items-center gap-2 pt-1">
          {signed.keys_url ? (
            <a
              href={signed.keys_url}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-secondary px-2.5 py-1 text-xs"
              data-testid="receipt-keys-link"
            >
              <KeyRound className="h-3.5 w-3.5 flex-none" aria-hidden />
              {BUYER_RECEIPT_COPY.publicKeysLink}
            </a>
          ) : null}
          {signed.signed && signed.receipt_url ? (
            <a
              href={signed.receipt_url}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-secondary px-2.5 py-1 text-xs"
              data-testid="receipt-signed-json-link"
            >
              <FileCheck2 className="h-3.5 w-3.5 flex-none" aria-hidden />
              {BUYER_RECEIPT_COPY.signedReceiptJsonLink}
            </a>
          ) : null}
        </div>
      </section>
    </article>
  );
}
