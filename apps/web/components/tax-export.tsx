"use client";

import { Download } from "lucide-react";
import { useState } from "react";
import { apiFetch } from "@/lib/api-client";
import { collectPages, EXPORT_PAGE_SIZE } from "@/lib/export-paging";
import {
  attachPayOrderRefunds,
  PAY_ORDER_REFUND_EXPORT_COLUMNS,
  payOrderExportRowsWithRefunds,
  SETTLEMENT_EXPORT_COLUMNS,
  settlementExportRows,
} from "@/lib/csv-export";
import { dayToIso, EXPORT_ASSETS, type ExportAsset, type PayOrdersPage } from "@/lib/pay-ops";
import { isValidRange, rangeToQuery, type DateRange } from "@/lib/range";
import { TAX_CSV_COLUMNS, type EndpointRead, type SettlementRead } from "@/lib/types";
import { ExportButtons, type ExportResult } from "./export-buttons";

function inRange(iso: string | null | undefined, range: DateRange): boolean {
  if (!iso) return false;
  const day = iso.slice(0, 10);
  return day >= range.from && day <= range.to;
}

const settlementKey = (r: SettlementRead) => r.created_at;
/** A settlement is never settled before it was created, so settled_at is the latest day it can match the range on. */
const settlementLatest = (r: SettlementRead) => (r.settled_at && r.settled_at > r.created_at ? r.settled_at : r.created_at);

async function loadSettlements(range: DateRange, endpoints: readonly EndpointRead[]): Promise<ExportResult> {
  const page = await collectPages<SettlementRead>(
    (_limit, offset) => apiFetch<SettlementRead[]>("/api/settlements?limit=" + EXPORT_PAGE_SIZE + "&offset=" + offset),
    range,
    settlementKey,
    settlementLatest,
  );
  const slugById = new Map(endpoints.map((e) => [e.id, e.slug]));
  return { rows: settlementExportRows(page.rows.filter((r) => inRange(r.settled_at ?? r.created_at, range)), slugById), truncated: page.truncated };
}

async function loadPayOrders(range: DateRange): Promise<ExportResult> {
  // The gateway filters this list by created_at (from_ts/to_ts), so the ordering key is also the range key.
  const page = await collectPages<PayOrdersPage["orders"][number]>(async (limit, offset) => {
    const qs = new URLSearchParams({ from_ts: range.from, to_ts: range.to, limit: String(limit), offset: String(offset) });
    const res = await fetch("/api/pay/orders?" + qs.toString(), { credentials: "same-origin", cache: "no-store" });
    if (res.status === 503 || res.status === 404) return null; // KasGate Pay not enabled on this gateway: nothing to export
    if (!res.ok) throw new Error("Pay orders could not be loaded (HTTP " + res.status + ").");
    const data = (await res.json()) as PayOrdersPage;
    return Array.isArray(data.orders) ? data.orders : [];
  }, range, (o) => (typeof o.created_at === "string" ? o.created_at : null));
  const orders = await attachPayOrderRefunds(page.rows, range);
  return { rows: payOrderExportRowsWithRefunds(orders), truncated: page.truncated };
}

const PAY_EXPORT_TRUNCATED_WARNING = "Export limited to 10,000 rows — narrow the date range or settlement asset filter for complete records.";

export function TaxExport({ range, onRangeChange, endpoints = [] }: { range: DateRange; onRangeChange: (next: DateRange) => void; endpoints?: readonly EndpointRead[] }) {
  const valid = isValidRange(range);
  const href = "/api/tax-report?" + rangeToQuery(range);
  const [asset, setAsset] = useState<ExportAsset>("ALL");
  const [payBusy, setPayBusy] = useState<"csv" | "json" | null>(null);
  const [payTruncated, setPayTruncated] = useState(false);
  const [payError, setPayError] = useState<string | null>(null);

  async function runPayExport(format: "csv" | "json") {
    if (!valid) return;
    setPayBusy(format);
    setPayError(null);
    try {
      const qs = new URLSearchParams({ format, asset });
      const fromIso = dayToIso(range.from);
      const toIso = dayToIso(range.to, true);
      if (fromIso) qs.set("from", fromIso);
      if (toIso) qs.set("to", toIso);
      const res = await fetch("/api/pay/export?" + qs.toString(), { credentials: "same-origin", cache: "no-store" });
      if (!res.ok) {
        let message = "Export failed (HTTP " + res.status + ").";
        try {
          const parsed = JSON.parse(await res.text()) as { error?: unknown };
          if (typeof parsed.error === "string") message = parsed.error;
        } catch {
          /* keep generic */
        }
        setPayError(message);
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
      setPayTruncated(truncated);
      const disp = res.headers.get("content-disposition");
      const m = disp ? /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disp) : null;
      const name = (m?.[1] ? m[1].replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 120) : "") || "kasgate-pay-orders." + format;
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
      setPayError("Network error — check your connection and try again.");
    } finally {
      setPayBusy(null);
    }
  }

  return (
    <section className="card p-5" aria-labelledby="range-heading">
      <div className="flex flex-wrap items-end gap-4">
        <div className="min-w-[200px] flex-1">
          <h2 id="range-heading" className="text-lg font-medium text-zinc-100">
            Period & tax export
          </h2>
          <p className="text-xs text-zinc-500">UTC days, inclusive. Drives analytics above and the 1-click accounting CSV.</p>
        </div>
        <div>
          <label htmlFor="range-from" className="label">
            From
          </label>
          <input id="range-from" type="date" className="input" value={range.from} max={range.to} onChange={(e) => onRangeChange({ ...range, from: e.target.value })} />
        </div>
        <div>
          <label htmlFor="range-to" className="label">
            To
          </label>
          <input id="range-to" type="date" className="input" value={range.to} min={range.from} onChange={(e) => onRangeChange({ ...range, to: e.target.value })} />
        </div>
        {valid ? (
          <a href={href} download className="btn-primary">
            <Download className="h-4 w-4" aria-hidden />
            Download tax CSV
          </a>
        ) : (
          <button type="button" className="btn-primary" disabled>
            <Download className="h-4 w-4" aria-hidden />
            Download tax CSV
          </button>
        )}
      </div>
      <p className="mt-3 break-all font-mono text-[11px] text-zinc-600">Columns: {TAX_CSV_COLUMNS.join(", ")}</p>
      <div className="mt-4 grid gap-3 border-t border-zinc-800 pt-4 sm:grid-cols-2">
        <div className="min-w-0">
          <p className="text-sm text-zinc-200">API call settlements</p>
          <p className="mb-2 text-xs text-zinc-500">Every paid call in the period, with the USD value fixed at settlement.</p>
          <ExportButtons kind="settlements" columns={SETTLEMENT_EXPORT_COLUMNS} load={() => loadSettlements(range, endpoints)} disabled={!valid} />
        </div>
        <div className="min-w-0">
          <p className="text-sm text-zinc-200">KasGate Pay orders & receipts</p>
          <p className="mb-2 text-xs text-zinc-500">Checkouts in the period with fees, net settlement, txids and receipt ids, followed by each completed refund and its amount in the refunded asset.</p>
          <ExportButtons kind="pay-orders" columns={PAY_ORDER_REFUND_EXPORT_COLUMNS} load={() => loadPayOrders(range)} disabled={!valid} />
          <div className="mt-3 flex flex-wrap items-end gap-2" data-testid="tax-pay-export">
            <div>
              <label htmlFor="tax-pay-asset" className="label">
                Settlement asset
              </label>
              <select
                id="tax-pay-asset"
                className="input"
                value={asset}
                onChange={(e) => setAsset(e.target.value as ExportAsset)}
                data-testid="tax-pay-asset"
              >
                {EXPORT_ASSETS.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            </div>
            <button
              type="button"
              className="btn-secondary"
              disabled={!valid || payBusy !== null}
              onClick={() => void runPayExport("csv")}
              data-testid="tax-pay-export-csv"
            >
              <Download className="h-4 w-4" aria-hidden />
              {payBusy === "csv" ? "Preparing…" : "Bookkeeping CSV"}
            </button>
            <button
              type="button"
              className="btn-secondary"
              disabled={!valid || payBusy !== null}
              onClick={() => void runPayExport("json")}
              data-testid="tax-pay-export-json"
            >
              {payBusy === "json" ? "Preparing…" : "Bookkeeping JSON"}
            </button>
          </div>
          {payTruncated ? (
            <p className="mt-2 text-xs text-amber-300" role="status" data-testid="tax-pay-export-truncated">
              {PAY_EXPORT_TRUNCATED_WARNING}
            </p>
          ) : null}
          {payError ? (
            <p className="mt-2 text-xs text-red-400" role="alert">
              {payError}
            </p>
          ) : null}
        </div>
      </div>
      <p className="mt-3 text-[11px] text-zinc-600">Built in your browser. CSV follows RFC 4180; cells that start with =, +, -, @, |, their full-width forms, or leading whitespace or control characters before them are prefixed with &apos; so spreadsheets never run them as formulas.</p>
    </section>
  );
}
