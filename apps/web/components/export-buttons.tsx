"use client";

import { FileJson, FileSpreadsheet } from "lucide-react";
import { useState } from "react";
import { exportFileName, toCsv, toJsonExport, type ExportRow } from "@/lib/csv-export";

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
export function ExportButtons({ kind, columns, load, disabled }: { kind: string; columns: readonly string[]; load: () => Promise<ExportRow[]>; disabled?: boolean }) {
  const [busy, setBusy] = useState<"csv" | "json" | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function run(format: "csv" | "json") {
    setBusy(format);
    setError(null);
    try {
      const rows = await load();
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
    </div>
  );
}
