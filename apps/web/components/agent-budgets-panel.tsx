"use client";

import { AlertTriangle, KeyRound, Plus, RefreshCw, ShieldCheck, X } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import {
  AGENT_BUDGET_LABEL_MAX,
  buildAgentBudgetEnvSnippet,
  displayStatus,
  formatSompiAsKas,
  kasInputToSompi,
  parseEndpointSlugs,
  sompiToKasExact,
  spendPercent,
  validateCapOrdering,
  type AgentBudgetCreateResponse,
  type AgentBudgetDisplayStatus,
  type AgentBudgetKey,
  type AgentBudgetKeysResponse,
} from "@/lib/agent-budgets";
import { CopyButton } from "./copy-button";
import { ErrorBanner, Spinner } from "./ui";

interface AgentBudgetsPanelProps {
  reloadKey: number;
  onUnauthorized?: () => void;
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return "Never";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString(undefined, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const STATUS_LABELS: Record<AgentBudgetDisplayStatus, string> = {
  active: "Active",
  revoked: "Revoked",
  expired: "Expired",
};

function statusBadgeClass(status: AgentBudgetDisplayStatus): string {
  if (status === "active") return "border-kas-700/80 bg-kas-950/60 text-kas-300";
  if (status === "expired") return "border-amber-700/80 bg-amber-950/50 text-amber-300";
  return "border-red-800/80 bg-red-950/50 text-red-300";
}

function SpendBar({ label, spent, limit, testId }: { label: string; spent: unknown; limit: unknown; testId: string }) {
  const pct = spendPercent(spent, limit);
  return (
    <div className="min-w-0" data-agent-budget-bar={testId}>
      <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-2 text-xs">
        <span className="text-zinc-400">{label}</span>
        <span className="font-mono text-zinc-300" data-agent-budget-bar-text={testId}>
          {formatSompiAsKas(spent as string)} / {formatSompiAsKas(limit as string)} KAS
        </span>
      </div>
      <div
        className="mt-1 h-2 w-full overflow-hidden rounded-full bg-zinc-800"
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(pct)}
      >
        <div
          className={"h-full rounded-full " + (pct >= 90 ? "bg-amber-400" : "bg-kas-400")}
          style={{ width: pct + "%" }}
        />
      </div>
    </div>
  );
}

export function AgentBudgetsPanel({ reloadKey, onUnauthorized }: AgentBudgetsPanelProps) {
  const [keys, setKeys] = useState<AgentBudgetKey[]>([]);
  const [unavailable, setUnavailable] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [label, setLabel] = useState("");
  const [maxPerCall, setMaxPerCall] = useState("");
  const [dailyLimit, setDailyLimit] = useState("");
  const [totalLimit, setTotalLimit] = useState("");
  const [slugsInput, setSlugsInput] = useState("");
  const [expiresInput, setExpiresInput] = useState("");
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  // One time plaintext key, held in memory only.
  const [revealed, setRevealed] = useState<{ key: string; label: string; maxPerCallKas: string; dailyKas: string } | null>(null);

  const [confirmRevokeId, setConfirmRevokeId] = useState<string | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const loadKeys = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<AgentBudgetKeysResponse>("/api/agent-budgets/keys");
      setKeys(Array.isArray(res?.keys) ? res.keys : []);
      setUnavailable(res?.unavailable === true);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized?.();
        return;
      }
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, [onUnauthorized]);

  useEffect(() => {
    void loadKeys();
  }, [loadKeys, reloadKey]);

  async function createKey(event: React.FormEvent) {
    event.preventDefault();
    setFormError(null);
    const cleanLabel = label.trim();
    if (!cleanLabel) return setFormError("Enter a label for this key.");
    if (cleanLabel.length > AGENT_BUDGET_LABEL_MAX) return setFormError("Label must be at most " + AGENT_BUDGET_LABEL_MAX + " characters.");
    const perCall = kasInputToSompi(maxPerCall);
    const daily = kasInputToSompi(dailyLimit);
    const total = kasInputToSompi(totalLimit);
    if (perCall === null) return setFormError("Max per call must be a KAS amount greater than zero, with up to 8 decimals.");
    if (daily === null) return setFormError("Daily limit must be a KAS amount greater than zero, with up to 8 decimals.");
    if (total === null) return setFormError("Total limit must be a KAS amount greater than zero, with up to 8 decimals.");
    const order = validateCapOrdering(perCall, daily, total);
    if (!order.ok) return setFormError("Max per call must be at most the daily limit, and the daily limit at most the total limit.");
    const slugs = parseEndpointSlugs(slugsInput);
    if (!slugs.ok) return setFormError("Allowed endpoints must be slugs separated by commas or spaces, for example the slug of a directory endpoint.");
    let expiresAt: string | null = null;
    if (expiresInput.trim()) {
      const t = new Date(expiresInput).getTime();
      if (Number.isNaN(t)) return setFormError("Expiry must be a valid date and time.");
      if (t <= Date.now()) return setFormError("Expiry must be in the future.");
      expiresAt = new Date(t).toISOString();
    }

    setCreating(true);
    try {
      const res = await apiFetch<AgentBudgetCreateResponse>("/api/agent-budgets/keys", {
        method: "POST",
        body: {
          label: cleanLabel,
          max_per_call_sompi: Number(perCall),
          daily_limit_sompi: Number(daily),
          total_limit_sompi: Number(total),
          ...(slugs.value.length > 0 ? { allowed_endpoint_slugs: slugs.value } : {}),
          expires_at: expiresAt,
        },
      });
      if (res && typeof res.key === "string" && res.key) {
        setRevealed({
          key: res.key,
          label: cleanLabel,
          maxPerCallKas: sompiToKasExact(perCall),
          dailyKas: sompiToKasExact(daily),
        });
      }
      setLabel("");
      setMaxPerCall("");
      setDailyLimit("");
      setTotalLimit("");
      setSlugsInput("");
      setExpiresInput("");
      await loadKeys();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized?.();
        return;
      }
      setFormError(errorMessage(err));
    } finally {
      setCreating(false);
    }
  }

  async function revokeKey(id: string) {
    setRevokingId(id);
    setActionError(null);
    try {
      await apiFetch<unknown>("/api/agent-budgets/keys/" + encodeURIComponent(id) + "/revoke", { method: "POST", body: {} });
      setConfirmRevokeId(null);
      await loadKeys();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized?.();
        return;
      }
      setActionError(errorMessage(err));
    } finally {
      setRevokingId(null);
    }
  }

  const snippet = buildAgentBudgetEnvSnippet({
    key: revealed?.key ?? null,
    maxPerCallKas: revealed?.maxPerCallKas ?? null,
    dailyLimitKas: revealed?.dailyKas ?? null,
  });

  return (
    <section className="card min-w-0 space-y-5 p-5" aria-labelledby="agent-budgets-heading" data-testid="agent-budgets-panel">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 id="agent-budgets-heading" className="flex items-center gap-2 text-lg font-medium text-zinc-100">
            <ShieldCheck className="h-5 w-5 text-kas-300" aria-hidden />
            Agent Budgets
          </h2>
          <p className="mt-0.5 max-w-2xl text-xs text-zinc-500">
            Create scoped budget keys for autonomous agents and MCP clients. Each key has a per call cap, a daily limit and a total limit, an optional endpoint allowlist and expiry, and can be revoked instantly.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Link href="/docs/agent-budgets" className="btn-secondary text-xs">
            Agent budget docs
          </Link>
          <button type="button" className="btn-secondary text-xs" onClick={() => void loadKeys()} disabled={loading}>
            <RefreshCw className={"h-3.5 w-3.5 " + (loading ? "animate-spin" : "")} aria-hidden />
            Refresh
          </button>
        </div>
      </div>

      {revealed ? (
        <div className="min-w-0 rounded-lg border border-kas-700/70 bg-kas-950/40 p-4" role="status" data-testid="agent-budget-reveal">
          <div className="flex min-w-0 items-start justify-between gap-3">
            <div className="min-w-0">
              <p className="flex items-center gap-2 text-sm font-medium text-kas-200">
                <KeyRound className="h-4 w-4" aria-hidden />
                New budget key for {revealed.label}
              </p>
              <p className="mt-1 text-xs text-amber-300" data-testid="agent-budget-shown-once">
                This key is shown once. Copy it now and store it somewhere safe. KasGate cannot show it again.
              </p>
            </div>
            <button
              type="button"
              className="btn-secondary px-2 py-1 text-xs"
              onClick={() => setRevealed(null)}
              aria-label="Dismiss the new key banner"
              data-testid="agent-budget-reveal-dismiss"
            >
              <X className="h-3.5 w-3.5" aria-hidden />
            </button>
          </div>
          <div className="mt-3 flex min-w-0 flex-wrap items-center gap-2">
            <code className="min-w-0 flex-1 break-all rounded-md border border-zinc-800 bg-zinc-950/80 px-3 py-2 font-mono text-xs text-zinc-100" data-testid="agent-budget-revealed-key">
              {revealed.key}
            </code>
            <CopyButton value={revealed.key} label="Copy key" />
          </div>
        </div>
      ) : null}

      {unavailable ? (
        <div className="flex min-w-0 items-start gap-2 rounded-lg border border-amber-800/70 bg-amber-950/30 p-3 text-xs text-amber-200" data-testid="agent-budgets-unavailable">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
          <p>Agent budget keys are rolling out and are not available on this network yet. Check back soon.</p>
        </div>
      ) : null}

      {error ? <ErrorBanner message={error} /> : null}

      <form onSubmit={(e) => void createKey(e)} className="min-w-0 space-y-3 rounded-lg border border-zinc-800 bg-zinc-950/50 p-4" data-testid="agent-budget-form">
        <h3 className="text-sm font-medium text-zinc-100">Create a budget key</h3>
        <div className="grid min-w-0 gap-3 sm:grid-cols-2">
          <label className="min-w-0 text-xs text-zinc-400 sm:col-span-2">
            Label
            <input
              className="input mt-1 w-full"
              value={label}
              maxLength={AGENT_BUDGET_LABEL_MAX}
              onChange={(e) => setLabel(e.target.value)}
              placeholder="Research agent"
              data-testid="agent-budget-label"
            />
          </label>
          <label className="min-w-0 text-xs text-zinc-400">
            Max per call (KAS)
            <input className="input mt-1 w-full font-mono" inputMode="decimal" value={maxPerCall} onChange={(e) => setMaxPerCall(e.target.value)} placeholder="0.5" data-testid="agent-budget-max-per-call" />
          </label>
          <label className="min-w-0 text-xs text-zinc-400">
            Daily limit (KAS)
            <input className="input mt-1 w-full font-mono" inputMode="decimal" value={dailyLimit} onChange={(e) => setDailyLimit(e.target.value)} placeholder="5" data-testid="agent-budget-daily" />
          </label>
          <label className="min-w-0 text-xs text-zinc-400">
            Total limit (KAS)
            <input className="input mt-1 w-full font-mono" inputMode="decimal" value={totalLimit} onChange={(e) => setTotalLimit(e.target.value)} placeholder="50" data-testid="agent-budget-total" />
          </label>
          <label className="min-w-0 text-xs text-zinc-400">
            Expires (optional)
            <input className="input mt-1 w-full" type="datetime-local" value={expiresInput} onChange={(e) => setExpiresInput(e.target.value)} data-testid="agent-budget-expires" />
          </label>
          <label className="min-w-0 text-xs text-zinc-400 sm:col-span-2">
            Allowed endpoint slugs (optional, comma or space separated)
            <input className="input mt-1 w-full font-mono" value={slugsInput} onChange={(e) => setSlugsInput(e.target.value)} placeholder="kaspa-utxos, kaspa-tx-decode" data-testid="agent-budget-slugs" />
            <span className="mt-1 block text-[11px] text-zinc-500">Leave empty to allow every endpoint in the directory.</span>
          </label>
        </div>
        {formError ? (
          <p className="text-xs text-red-300" role="alert" data-testid="agent-budget-form-error">
            {formError}
          </p>
        ) : null}
        <button type="submit" className="btn-primary text-sm" disabled={creating || unavailable} data-testid="agent-budget-create">
          <Plus className="h-4 w-4" aria-hidden />
          {creating ? "Creating..." : "Create budget key"}
        </button>
      </form>

      <div className="min-w-0 space-y-3" data-testid="agent-budget-list">
        <h3 className="text-sm font-medium text-zinc-100">Your budget keys</h3>
        {actionError ? <ErrorBanner message={actionError} /> : null}
        {loading ? (
          <Spinner label="Loading budget keys" />
        ) : keys.length === 0 ? (
          <p className="rounded-lg border border-dashed border-zinc-800 p-4 text-center text-xs text-zinc-500" data-testid="agent-budget-empty">
            {unavailable ? "No budget keys to show yet." : "No budget keys yet. Create one above to give an agent a capped spending budget."}
          </p>
        ) : (
          <ul className="min-w-0 space-y-3">
            {keys.map((k) => {
              const status = displayStatus(k);
              const slugs = Array.isArray(k.allowed_endpoint_slugs) ? k.allowed_endpoint_slugs : [];
              return (
                <li key={k.id} className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/50 p-4" data-testid="agent-budget-item" data-agent-budget-status={status}>
                  <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="flex min-w-0 flex-wrap items-center gap-2">
                        <span className="break-words text-sm font-medium text-zinc-100">{k.label}</span>
                        <span className={"badge " + statusBadgeClass(status)} data-testid="agent-budget-status">
                          {STATUS_LABELS[status]}
                        </span>
                      </p>
                      <code className="mt-1 block break-all font-mono text-xs text-zinc-400" data-testid="agent-budget-prefix">
                        {k.key_prefix}
                        {k.key_prefix && !k.key_prefix.endsWith("...") ? "..." : ""}
                      </code>
                    </div>
                    {status === "active" ? (
                      confirmRevokeId === k.id ? (
                        <div className="flex flex-wrap items-center gap-2" data-testid="agent-budget-revoke-confirm">
                          <span className="text-xs text-zinc-300">Revoke this key?</span>
                          <button type="button" className="btn-secondary border-red-800 text-xs text-red-300" onClick={() => void revokeKey(k.id)} disabled={revokingId === k.id} data-testid="agent-budget-revoke-yes">
                            {revokingId === k.id ? "Revoking..." : "Yes, revoke"}
                          </button>
                          <button type="button" className="btn-secondary text-xs" onClick={() => setConfirmRevokeId(null)}>
                            Cancel
                          </button>
                        </div>
                      ) : (
                        <button type="button" className="btn-secondary text-xs" onClick={() => setConfirmRevokeId(k.id)} data-testid="agent-budget-revoke">
                          Revoke
                        </button>
                      )
                    ) : null}
                  </div>
                  <div className="mt-3 grid min-w-0 gap-3 sm:grid-cols-2">
                    <SpendBar label="Spent today" spent={k.spent_today_sompi} limit={k.daily_limit_sompi} testId="daily" />
                    <SpendBar label="Spent total" spent={k.spent_total_sompi} limit={k.total_limit_sompi} testId="total" />
                  </div>
                  <dl className="mt-3 grid min-w-0 gap-x-4 gap-y-1 text-xs sm:grid-cols-2">
                    <div className="flex min-w-0 flex-wrap gap-x-2">
                      <dt className="text-zinc-500">Per call cap</dt>
                      <dd className="font-mono text-zinc-300" data-testid="agent-budget-per-call">{formatSompiAsKas(k.max_per_call_sompi)} KAS</dd>
                    </div>
                    <div className="flex min-w-0 flex-wrap gap-x-2">
                      <dt className="text-zinc-500">Expires</dt>
                      <dd className="text-zinc-300">{k.expires_at ? formatDateTime(k.expires_at) : "No expiry"}</dd>
                    </div>
                    <div className="flex min-w-0 flex-wrap gap-x-2">
                      <dt className="text-zinc-500">Created</dt>
                      <dd className="text-zinc-300">{k.created_at ? formatDateTime(k.created_at) : "Unknown"}</dd>
                    </div>
                    <div className="flex min-w-0 flex-wrap gap-x-2">
                      <dt className="text-zinc-500">Last used</dt>
                      <dd className="text-zinc-300">{formatDateTime(k.last_used_at)}</dd>
                    </div>
                  </dl>
                  <div className="mt-3 flex min-w-0 flex-wrap items-center gap-1.5" data-testid="agent-budget-slugs-badges">
                    <span className="text-xs text-zinc-500">Endpoints:</span>
                    {slugs.length === 0 ? (
                      <span className="badge border-zinc-700 bg-zinc-900 text-zinc-300">All endpoints</span>
                    ) : (
                      slugs.map((s) => (
                        <span key={s} className="badge max-w-full break-all border-kas-800 bg-kas-900/30 font-mono text-kas-300">
                          {s}
                        </span>
                      ))
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/50 p-4" data-testid="agent-budget-snippet">
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-medium text-zinc-100">Quick config for your agent</h3>
          <CopyButton value={snippet} label="Copy config" />
        </div>
        <p className="mt-1 text-xs text-zinc-500">
          Set the budget key and local safety caps in the environment of your MCP client. Local caps are enforced on your machine in addition to the caps stored with the key.
        </p>
        <pre className="mt-3 max-w-full overflow-x-auto rounded-md border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs text-zinc-200">
          <code>{snippet}</code>
        </pre>
      </div>
    </section>
  );
}
