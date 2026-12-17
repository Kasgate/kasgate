"use client";

import { FileJson, FileSpreadsheet } from "lucide-react";
import { useState } from "react";
import { exportFileName, toCsv, toJsonExport, type ExportRow } from "@/lib/csv-export";
import { EXPORT_TRUNCATED_MESSAGE } from "@/lib/export-paging";

/** Rows to export, plus whether the loader hit its row limit before covering the whole period. */
export interface ExportResult {
  rows: ExportRow[];
  truncated: boolean;
}

function download(name: string, type: string, text: string) {
  const blob = new Blob([text], { type });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** Client-side Export CSV / Export JSON for tax and accounting. load() returns every row to export. */
export function ExportButtons({ kind, columns, load, disabled }: { kind: string; columns: readonly string[]; load: () => Promise<ExportResult>; disabled?: boolean }) {
  const [busy, setBusy] = useState<"csv" | "json" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [truncated, setTruncated] = useState(false);

  async function run(format: "csv" | "json") {
    setBusy(format);
    setError(null);
    setTruncated(false);
    try {
      const { rows, truncated: cut } = await load();
      setTruncated(cut);
      if (format === "csv") download(exportFileName(kind, "csv"), "text/csv;charset=utf-8", "\uFEFF" + toCsv(columns, rows));
      else download(exportFileName(kind, "json"), "application/json", toJsonExport(kind, columns, rows));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Export failed. Try again.");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-2" data-export={kind}>
      <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => void run("csv")} disabled={disabled || busy !== null}>
        <FileSpreadsheet className="h-3.5 w-3.5" aria-hidden />
        {busy === "csv" ? "Exporting…" : "Export CSV"}
      </button>
      <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => void run("json")} disabled={disabled || busy !== null}>
        <FileJson className="h-3.5 w-3.5" aria-hidden />
        {busy === "json" ? "Exporting…" : "Export JSON"}
      </button>
      {error ? (
        <span role="alert" className="text-xs text-red-300">
          {error}
        </span>
      ) : null}
      {truncated ? (
        <p role="alert" data-export-truncated={kind} className="w-full rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
          {EXPORT_TRUNCATED_MESSAGE}
        </p>
      ) : null}
    </div>
  );
}
