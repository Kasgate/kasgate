"use client";

import { Activity, AlertTriangle, CheckCircle2, Clock, RefreshCw, ShieldAlert, WifiOff } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { IS_TESTNET } from "@/lib/config";
import { formatDateTime } from "@/lib/format";
import {
  formatNumericSompiAsKas,
  offlineHealthFeed,
  parsePublicHealthFeed,
  spendUtilizationPct,
  type PublicHealthFeed,
  type PublicHealthStatus,
} from "@/lib/gatekeeper";

const STATUS_META: Record<
  PublicHealthStatus,
  { label: string; badgeClass: string; dotClass: string; description: string }
> = {
  healthy: {
    label: "Healthy",
    badgeClass: "border-emerald-700/80 bg-emerald-950/60 text-emerald-300",
    dotClass: "bg-emerald-400",
    description: IS_TESTNET ? "All recent testnet-10 canary probes succeeded." : "All recent canary probes succeeded.",
  },
  degraded: {
    label: "Degraded",
    badgeClass: "border-amber-700/80 bg-amber-950/60 text-amber-300",
    dotClass: "bg-amber-400",
    description: IS_TESTNET ? "One or more recent testnet-10 canary probes failed or slowed down." : "One or more recent canary probes failed or slowed down.",
  },
  down: {
    label: "Down",
    badgeClass: "border-red-700/80 bg-red-950/60 text-red-300",
    dotClass: "bg-red-400",
    description: IS_TESTNET ? "Recent testnet-10 canary probes are failing." : "Recent canary probes are failing.",
  },
  offline: {
    label: "Offline",
    badgeClass: "border-zinc-700 bg-zinc-900 text-zinc-300",
    dotClass: "bg-zinc-500",
    description: "Live canary feed is currently offline or not connected in this environment.",
  },
};

function formatInterval(seconds: number): string {
  if (!seconds || seconds <= 0) return "—";
  if (seconds < 60) return `Every ${seconds}s`;
  const mins = Math.round(seconds / 60);
  return mins === 1 ? "Every 1 min" : `Every ${mins} mins`;
}

export function GateKeeperHealthPanel() {
  const [feed, setFeed] = useState<PublicHealthFeed | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);

  const loadHealth = useCallback(async (isManual: boolean) => {
    if (isManual) setRefreshing(true);
    try {
      const res = await fetch("/api/gatekeeper/health", { cache: "no-store" });
      if (!res.ok) {
        setFeed(offlineHealthFeed());
        return;
      }
      const data: unknown = await res.json();
      setFeed(parsePublicHealthFeed(data) ?? offlineHealthFeed());
    } catch {
      setFeed(offlineHealthFeed());
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadHealth(false);
  }, [loadHealth]);

  const current = feed ?? offlineHealthFeed();
  const statusMeta = STATUS_META[current.status];
  const spendPct = spendUtilizationPct(current.spend_today_sompi, current.daily_cap_sompi);
  const barClass =
    spendPct >= 95 ? "bg-red-500" : spendPct >= 80 ? "bg-amber-400" : "bg-kas-400";

  return (
    <section className="card p-5 sm:p-6" aria-labelledby="gatekeeper-health-heading">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Activity className="h-5 w-5 shrink-0 text-kas-400" aria-hidden />
            <h2 id="gatekeeper-health-heading" className="text-lg font-semibold text-zinc-100">
              Live Public Canary Health
            </h2>
            {loading ? (
              <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400">Checking…</span>
            ) : (
              <span className={`badge inline-flex items-center gap-1.5 font-mono ${statusMeta.badgeClass}`}>
                <span className={`h-2 w-2 rounded-full ${statusMeta.dotClass}`} aria-hidden />
                {statusMeta.label}
              </span>
            )}
          </div>
          <p className="mt-1.5 text-sm text-zinc-400">
            {loading ? (IS_TESTNET ? "Loading latest Kaspa testnet-10 canary feed…" : "Loading latest Kaspa mainnet canary feed…") : statusMeta.description}
          </p>
        </div>

        <button
          type="button"
          onClick={() => void loadHealth(true)}
          disabled={refreshing || loading}
          className="btn-secondary shrink-0 px-3 py-1.5 text-xs"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} aria-hidden />
          {refreshing ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      <dl className="mt-5 grid gap-3 sm:grid-cols-3">
        <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <dt className="text-xs uppercase tracking-wide text-zinc-500">24h uptime</dt>
          <dd className="mt-1 font-mono text-2xl font-semibold text-zinc-100">
            {current.last_24h_runs === 0 ? "—" : `${current.uptime_24h_pct.toFixed(2)}%`}
          </dd>
          <p className="mt-1 text-xs text-zinc-500">
            {current.last_24h_runs > 0
              ? `${current.last_24h_runs.toLocaleString("en-US")} runs · ${formatInterval(current.canary_interval_seconds)}`
              : "No canary runs reported yet"}
          </p>
        </div>

        <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <dt className="text-xs uppercase tracking-wide text-zinc-500">{IS_TESTNET ? "Daily testnet spend vs cap" : "Daily spend vs cap"}</dt>
          <dd className="mt-1 font-mono text-lg font-semibold text-zinc-100">
            {formatNumericSompiAsKas(current.spend_today_sompi)} / {formatNumericSompiAsKas(current.daily_cap_sompi)} KAS
          </dd>
          <div className="mt-2 h-2 w-full overflow-hidden rounded-full bg-zinc-800" role="progressbar" aria-valuenow={spendPct} aria-valuemin={0} aria-valuemax={100} aria-label={IS_TESTNET ? "Daily testnet spend cap utilization" : "Daily spend cap utilization"}>
            <div className={`h-full rounded-full transition-all ${barClass}`} style={{ width: `${spendPct}%` }} />
          </div>
          <p className="mt-1.5 font-mono text-xs text-zinc-500">
            {current.daily_cap_sompi > 0 ? `${spendPct}% of daily cap${IS_TESTNET ? " (testnet KAS)" : ""}` : "Cap reported when canary is live"}
          </p>
        </div>

        <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <dt className="text-xs uppercase tracking-wide text-zinc-500">Feed snapshot</dt>
          <dd className="mt-1 flex items-center gap-1.5 font-mono text-sm text-zinc-200">
            <Clock className="h-3.5 w-3.5 shrink-0 text-zinc-500" aria-hidden />
            <span className="break-words">{loading || current.status === "offline" ? "—" : formatDateTime(current.updated_at)}</span>
          </dd>
          <p className="mt-1.5 font-mono text-xs text-zinc-500">Network: {IS_TESTNET ? current.network : "kaspa:mainnet"}</p>
        </div>
      </dl>

      {current.status === "offline" && current.checks.length === 0 ? (
        <div className="mt-5 flex items-start gap-3 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
          <WifiOff className="mt-0.5 h-4 w-4 shrink-0 text-zinc-500" aria-hidden />
          <div>
            <p className="font-medium text-zinc-200">Canary feed is currently offline</p>
            <p className="mt-1 text-xs text-zinc-400">
              This panel reads live probes from <code className="font-mono text-zinc-300">/api/gatekeeper/health</code>. When the public canary feed
              is reachable, recent checks, latency, payment modes, and {IS_TESTNET ? "testnet " : ""}spend appear here automatically.
            </p>
          </div>
        </div>
      ) : (
        <div className="mt-5">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-medium text-zinc-200">Recent canary checks</h3>
            <span className="font-mono text-xs text-zinc-500">{current.checks.length} reported</span>
          </div>

          {current.checks.length === 0 ? (
            <p className="mt-2 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
              No individual probe results in the latest snapshot.
            </p>
          ) : (
            <div className="mt-3 space-y-2">
              {current.checks.map((check, idx) => (
                <div
                  key={`${check.target}-${check.checked_at}-${idx}`}
                  className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3.5 text-sm"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      {check.ok ? (
                        <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-400" aria-hidden />
                      ) : check.status_code !== null && check.status_code >= 500 ? (
                        <ShieldAlert className="h-4 w-4 shrink-0 text-red-400" aria-hidden />
                      ) : (
                        <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400" aria-hidden />
                      )}
                      <span className="break-all font-mono text-xs text-zinc-100 sm:text-sm">{check.target}</span>
                      <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400">{check.kind}</span>
                    </div>
                    <span
                      className={`badge font-mono ${
                        check.ok
                          ? "border-emerald-800 bg-emerald-950/50 text-emerald-300"
                          : "border-red-800 bg-red-950/50 text-red-300"
                      }`}
                    >
                      {check.ok ? "OK" : "FAIL"}
                      {check.status_code !== null ? ` · ${check.status_code}` : ""}
                    </span>
                  </div>

                  <div className="mt-2.5 flex flex-wrap gap-x-4 gap-y-1 font-mono text-xs text-zinc-400">
                    <span>Latency: {check.latency_ms} ms</span>
                    <span>Mode: {check.payment_mode || "—"}</span>
                    <span>Amount: {formatNumericSompiAsKas(check.amount_sompi)} KAS</span>
                    <span>Checked: {formatDateTime(check.checked_at)}</span>
                  </div>

                  {check.error ? (
                    <p className="mt-2 break-words rounded border border-red-900/60 bg-red-950/30 px-2.5 py-1.5 font-mono text-xs text-red-300">
                      {check.error}
                    </p>
                  ) : null}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
