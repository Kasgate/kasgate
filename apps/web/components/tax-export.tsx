"use client";

import { Download } from "lucide-react";
import { apiFetch } from "@/lib/api-client";
import { PAY_ORDER_EXPORT_COLUMNS, payOrderExportRows, SETTLEMENT_EXPORT_COLUMNS, settlementExportRows, type ExportRow } from "@/lib/csv-export";
import type { PayOrdersPage } from "@/lib/pay-ops";
import { isValidRange, rangeToQuery, type DateRange } from "@/lib/range";
import { TAX_CSV_COLUMNS, type EndpointRead, type SettlementRead } from "@/lib/types";
import { ExportButtons } from "./export-buttons";

const PAGE = 200;
const MAX_PAGES = 50;

function inRange(iso: string | null | undefined, range: DateRange): boolean {
  if (!iso) return false;
  const day = iso.slice(0, 10);
  return day >= range.from && day <= range.to;
}

async function loadSettlements(range: DateRange, endpoints: readonly EndpointRead[]): Promise<ExportRow[]> {
  const all: SettlementRead[] = [];
  for (let page = 0; page < MAX_PAGES; page++) {
    const rows = await apiFetch<SettlementRead[]>("/api/settlements?limit=" + PAGE + "&offset=" + page * PAGE);
    all.push(...rows);
    if (rows.length < PAGE) break;
  }
  const slugById = new Map(endpoints.map((e) => [e.id, e.slug]));
  return settlementExportRows(all.filter((r) => inRange(r.settled_at ?? r.created_at, range)), slugById);
}

async function loadPayOrders(range: DateRange): Promise<ExportRow[]> {
  const orders: PayOrdersPage["orders"] = [];
  for (let page = 0; page < MAX_PAGES; page++) {
    const qs = new URLSearchParams({ from_ts: range.from, to_ts: range.to, limit: String(PAGE), offset: String(page * PAGE) });
    const res = await fetch("/api/pay/orders?" + qs.toString(), { credentials: "same-origin", cache: "no-store" });
    if (res.status === 503 || res.status === 404) break; // KasGate Pay not enabled on this gateway: nothing to export
    if (!res.ok) throw new Error("Pay orders could not be loaded (HTTP " + res.status + ").");
    const data = (await res.json()) as PayOrdersPage;
    const batch = Array.isArray(data.orders) ? data.orders : [];
    orders.push(...batch);
    if (batch.length < PAGE || orders.length >= (typeof data.total === "number" ? data.total : Infinity)) break;
  }
  return payOrderExportRows(orders);
}

export function TaxExport({ range, onRangeChange, endpoints = [] }: { range: DateRange; onRangeChange: (next: DateRange) => void; endpoints?: readonly EndpointRead[] }) {
  const valid = isValidRange(range);
  const href = "/api/tax-report?" + rangeToQuery(range);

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
          <p className="mb-2 text-xs text-zinc-500">Checkouts in the period with fees, net settlement, txids and receipt ids.</p>
          <ExportButtons kind="pay-orders" columns={PAY_ORDER_EXPORT_COLUMNS} load={() => loadPayOrders(range)} disabled={!valid} />
        </div>
      </div>
      <p className="mt-3 text-[11px] text-zinc-600">Built in your browser. CSV follows RFC 4180; cells that start with =, +, -, @, tab or CR are prefixed with &apos; so spreadsheets never run them as formulas.</p>
    </section>
  );
}
