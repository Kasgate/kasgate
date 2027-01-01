"use client";

import { Download, ShieldCheck } from "lucide-react";
import { verbatimReceiptJson, type ItemizedReceiptView } from "@/lib/kasgate-pay";
import { formatKasAmount } from "@/lib/buyer-receipt";
import { CopyButton } from "./copy-button";
import { KasGateMark } from "./kasgate-mark";

/** Pretty JSON of a receipt object; keys are kept exactly as given (no sorting, renaming or wrapping). */
export function itemizedReceiptJson(receipt: Record<string, unknown>): string {
  return verbatimReceiptJson(receipt);
}

/** Saves JSON via a Blob URL (no HTML involved). */
export function downloadJsonFile(json: string, name: string): void {
  const blob = new Blob([json + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name.replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 120);
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function lineTotal(unitUsd: string, quantity: number): string {
  const m = /^(0|[1-9][0-9]*)(?:\.([0-9]{1,2}))?$/.exec(unitUsd);
  if (!m) return "\u2014";
  const cents = (Number(m[1]) * 100 + Number((m[2] ?? "").padEnd(2, "0"))) * quantity;
  return "$" + Math.floor(cents / 100).toLocaleString("en-US") + "." + String(cents % 100).padStart(2, "0");
}

function Row({ label, value, mono = false, testId }: { label: string; value: string; mono?: boolean; testId?: string }) {
  return (
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-4 gap-y-0.5 border-b border-zinc-800/70 py-1.5 last:border-0">
      <dt className="text-xs text-zinc-500">{label}</dt>
      <dd className={"min-w-0 max-w-full text-right text-sm text-zinc-200 " + (mono ? "break-all font-mono text-xs" : "break-words")} data-testid={testId}>
        {value}
      </dd>
    </div>
  );
}

/** Itemized cryptographic receipt: every value is rendered as React text; copy and download share one JSON form. */
/**
 * Itemized cryptographic receipt. `raw` is the gateway's itemized_receipt exactly as received; Copy JSON and Download
 * JSON export it verbatim (so signature verification against the gateway's canonical JSON succeeds). Without a raw
 * gateway receipt (local demo) the buttons are hidden.
 */
export function ItemizedReceipt({ receipt, raw, title = "Itemized receipt", testId }: { receipt: ItemizedReceiptView; raw: Record<string, unknown> | null; title?: string; testId?: string }) {
  const json = raw ? itemizedReceiptJson(raw) : null;
  const fileName = "kasgate-receipt-" + (receipt.receipt_id ?? receipt.session_id) + ".json";
  return (
    <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950 p-3 sm:p-4" data-testid={testId}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="flex items-center gap-2 text-sm font-semibold text-zinc-100">
          <KasGateMark className="h-5 w-auto flex-none" />
          <ShieldCheck className="h-4 w-4 text-kas-400" aria-hidden />
          {title}
        </h3>
        {json !== null ? (
          <div className="flex flex-wrap gap-2">
            <CopyButton value={json} label="Copy JSON" />
            <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => downloadJsonFile(json, fileName)}>
              <Download className="h-3.5 w-3.5" aria-hidden />
              Download JSON
            </button>
          </div>
        ) : null}
      </div>
      <div className="mt-2 flex flex-wrap gap-2">
        {receipt.tn10_sandbox ? (
          <span className="badge border-violet-800 bg-violet-950/50 font-mono text-violet-300" data-testid="tn10-sandbox-badge">
            tn10_sandbox
          </span>
        ) : null}
        <span className={"badge " + (receipt.proof.signed ? "border-kas-800 bg-kas-900/30 text-kas-300" : "border-amber-800 bg-amber-950/40 text-amber-300")}>
          {receipt.proof.signed ? "Gateway signed: verify server side" : "Unsigned"}
        </span>
        <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400">{receipt.network}</span>
      </div>
      <dl className="mt-3">
        <Row label="Receipt ID" value={receipt.receipt_id ?? "—"} mono testId="receipt-id" />
        {receipt.order_id ? <Row label="Order ID" value={receipt.order_id} mono /> : null}
        {receipt.invoice_id ? <Row label="Invoice ID" value={receipt.invoice_id} mono /> : null}
        {receipt.line_items.map((item, i) => (
          <Row key={i} label={item.quantity + " × " + item.name + (item.sku ? " · " + item.sku : "")} value={lineTotal(item.unit_usd, item.quantity)} />
        ))}
        <Row label="Gross" value={"$" + receipt.gross_usd + " USD"} />
        <Row label="Paid in KAS" value={formatKasAmount(receipt.kas_amount, raw?.gross_sompi ?? raw?.quoted_sompi)} />
        <Row label="Spot rate" value={"1 KAS = $" + receipt.kas_usd_rate.replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1")} />
        <Row label="Platform fee" value={formatKasAmount(receipt.platform_fee_kas, raw?.platform_fee_sompi)} />
        <Row label="Net settlement" value={formatKasAmount(receipt.net_settlement_kas, raw?.net_settlement_sompi)} />
        <Row label="L1 kas_tx_id" value={receipt.kas_tx_id ?? "—"} mono />
        <Row label={"Settlement hash" + (receipt.settlement_asset ? " (" + receipt.settlement_asset + " " + receipt.settlement_chain + ")" : "")} value={receipt.settlement_tx_hash ?? "—"} mono />
        <Row label="Signature proof" value={receipt.proof.signature ?? "Unsigned"} mono />
        {receipt.proof.key_id ? <Row label="Signing key_id" value={receipt.proof.key_id} mono /> : null}
      </dl>
    </div>
  );
}
