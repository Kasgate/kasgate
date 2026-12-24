"use client";

import { ChevronUp, Loader2, Play } from "lucide-react";
import { useState } from "react";
import {
  formatPlaygroundBody,
  statusBadgeTone,
  type PlaygroundTrialResponse,
} from "@/lib/directory-playground";
import { CopyButton } from "./copy-button";

export function DirectoryPlaygroundTrial({
  slug,
  freeTrialCalls,
}: {
  slug: string;
  freeTrialCalls: number;
}) {
  const [running, setRunning] = useState(false);
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<PlaygroundTrialResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (freeTrialCalls <= 0) return null;

  async function runTrial() {
    setRunning(true);
    setError(null);
    setOpen(true);
    try {
      const response = await fetch(`/api/directory/${encodeURIComponent(slug)}/playground-trial`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const payload = (await response.json().catch(() => null)) as
        | (PlaygroundTrialResponse & { error?: string; unavailable?: boolean })
        | null;

      if (!response.ok) {
        if (response.status === 429) {
          setError(payload?.error || "Rate limit reached for free trial calls. Please wait a moment and try again.");
        } else if (response.status === 503 || payload?.unavailable) {
          setError(payload?.error || "Playground trial is temporarily unavailable.");
        } else {
          setError(payload?.error || `Free trial request failed with HTTP ${response.status}.`);
        }
        setResult(null);
        return;
      }

      if (!payload || typeof payload.upstream_status !== "number") {
        setError("Unexpected response from playground trial endpoint.");
        setResult(null);
        return;
      }

      setResult(payload);
    } catch {
      setError("Network error while running the free trial call.");
      setResult(null);
    } finally {
      setRunning(false);
    }
  }

  const formatted = result ? formatPlaygroundBody(result.body, result.content_type) : null;
  const tone = result ? statusBadgeTone(result.upstream_status) : "ok";
  const statusClass =
    tone === "ok"
      ? "border-emerald-700/70 bg-emerald-500/15 text-emerald-300"
      : tone === "warn"
        ? "border-amber-700/70 bg-amber-500/15 text-amber-300"
        : "border-rose-700/70 bg-rose-500/15 text-rose-300";

  return (
    <div className="mt-3 min-w-0 max-w-full" data-playground-trial={slug}>
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => void runTrial()}
          disabled={running}
          data-playground-run={slug}
          className="btn-primary min-h-[38px] px-3.5 py-1.5 text-xs"
        >
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
          ) : (
            <Play className="h-3.5 w-3.5" aria-hidden />
          )}
          {running ? "Running trial…" : "Run Free Trial"}
        </button>
        <span className="badge border-kas-800/80 bg-kas-950/40 text-[11px] text-kas-300">
          {freeTrialCalls === 1 ? "1 free trial call" : `${freeTrialCalls} free trial calls`}
        </span>
      </div>

      {open && (error || result) ? (
        <div
          className="mt-3 min-w-0 max-w-full rounded-lg border border-zinc-800 bg-zinc-950/80 p-3"
          data-playground-result={slug}
        >
          {error ? (
            <div className="flex items-start justify-between gap-2">
              <p className="min-w-0 break-words text-xs text-amber-300" role="alert" data-playground-error={slug}>
                {error}
              </p>
              <button
                type="button"
                onClick={() => setOpen(false)}
                className="btn-ghost shrink-0 px-2 py-1 text-xs text-zinc-400 hover:text-zinc-200"
                aria-label="Collapse trial output"
              >
                <ChevronUp className="h-3.5 w-3.5" aria-hidden />
                Collapse
              </button>
            </div>
          ) : result && formatted ? (
            <div className="min-w-0 max-w-full">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className={"badge font-mono text-[11px] " + statusClass} data-playground-status={slug}>
                    HTTP {result.upstream_status}
                  </span>
                  <span
                    className="badge border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-300"
                    data-playground-latency={slug}
                  >
                    {Math.max(0, Math.round(result.latency_ms))} ms
                  </span>
                  {result.trial_mode ? (
                    <span className="badge border-kas-800 bg-kas-950/50 font-mono text-[11px] text-kas-300">
                      {result.trial_mode}
                    </span>
                  ) : null}
                  {result.truncated ? (
                    <span className="badge border-amber-800 bg-amber-950/40 text-[11px] text-amber-300">
                      Truncated
                    </span>
                  ) : null}
                </div>
                <div className="flex items-center gap-1.5">
                  <CopyButton value={formatted.text} label="Copy" />
                  <button
                    type="button"
                    onClick={() => setOpen(false)}
                    className="btn-ghost px-2 py-1 text-xs text-zinc-400 hover:text-zinc-200"
                  >
                    <ChevronUp className="h-3.5 w-3.5" aria-hidden />
                    Collapse
                  </button>
                </div>
              </div>
              <pre
                className="mt-2 max-h-72 max-w-full overflow-x-auto overflow-y-auto rounded-md border border-zinc-800/90 bg-zinc-950 p-2.5 text-left font-mono text-xs leading-relaxed text-zinc-200"
                data-playground-body={slug}
              >
                <code>{formatted.text}</code>
              </pre>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
