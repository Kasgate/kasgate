"use client";

import { IS_TESTNET } from "@/lib/config";

import { Ban, ExternalLink, FileCode2, Pencil, Plus, RotateCcw, X } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { privateConfigErrorMessage } from "@/lib/private-402";
import { listedPrice } from "@/lib/format";
import { endpointVisibility, isProfileOnlyAgent } from "@/lib/agent-endpoint-edit";
import { settlementRouteLabel } from "@/lib/settlement-route";
import type { EndpointRead, EndpointUpdate } from "@/lib/types";
import { classifyPayout409Error, type Payout409Info } from "@/lib/walletless";
import { CopyButton } from "./copy-button";
import { PayoutRequiredBanner } from "./payout-required-banner";
import { EndpointForm } from "./endpoint-form";
import { OpenApiImport } from "./openapi-import";
import { ErrorBanner, StatusBadge } from "./ui";
import { ReputationChip } from "./reputation-chip";
import { NodeHealthBadge } from "./node-health-badge";
import { ROLE_LABELS } from "@/lib/node-health";

// The vault first router is available on Testnet 10 only.
const SETTLEMENT_DESCRIPTION = IS_TESTNET
  ? "Settles on Kaspa L1 from the 0.6 KAS minimum. Below 20 KAS, buyers may pay from a prepaid vault."
  : "Settles on Kaspa L1 from the 0.6 KAS minimum.";

interface Props {
  endpoints: EndpointRead[];
  onChanged: () => void;
  onUnauthorized: () => void;
  onJumpToPayout?: () => void;
}

export function EndpointsPanel({ endpoints, onChanged, onUnauthorized, onJumpToPayout }: Props) {
  const [editing, setEditing] = useState<EndpointRead | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [payout409, setPayout409] = useState<Payout409Info | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [importing, setImporting] = useState(false);

  function handle(e: unknown, target: "list" | "form") {
    if (e instanceof ApiError && e.status === 401) {
      onUnauthorized();
      return;
    }
    const p409 = classifyPayout409Error(e);
    if (p409) {
      setPayout409(p409);
      return;
    }
    if (target === "form") setFormError(privateConfigErrorMessage(e));
    else setError(errorMessage(e));
  }

  async function save(endpoint: EndpointRead, payload: EndpointUpdate) {
    setBusyId(endpoint.id);
    setFormError(null);
    try {
      await apiFetch<EndpointRead>(`/api/endpoints/${endpoint.id}`, { method: "PATCH", body: payload });
      setEditing(null);
      onChanged();
    } catch (e) {
      handle(e, "form");
    } finally {
      setBusyId(null);
    }
  }

  async function toggleVisibility(endpoint: EndpointRead) {
    setBusyId(endpoint.id);
    setError(null);
    try {
      const visibility = endpointVisibility(endpoint) === "public" ? "private" : "public";
      await apiFetch<EndpointRead>(`/api/endpoints/${endpoint.id}`, { method: "PATCH", body: { visibility } satisfies EndpointUpdate });
      onChanged();
    } catch (e) {
      handle(e, "list");
    } finally {
      setBusyId(null);
    }
  }

  async function deactivate(endpoint: EndpointRead) {
    if (!window.confirm(`Deactivate "${endpoint.name}"? Buyers will receive 404 until you reactivate it.`)) return;
    setBusyId(endpoint.id);
    setError(null);
    try {
      await apiFetch<undefined>(`/api/endpoints/${endpoint.id}`, { method: "DELETE" });
      onChanged();
    } catch (e) {
      handle(e, "list");
    } finally {
      setBusyId(null);
    }
  }

  async function reactivate(endpoint: EndpointRead) {
    setBusyId(endpoint.id);
    setError(null);
    try {
      await apiFetch<EndpointRead>(`/api/endpoints/${endpoint.id}`, { method: "PATCH", body: { is_active: true } satisfies EndpointUpdate });
      onChanged();
    } catch (e) {
      handle(e, "list");
    } finally {
      setBusyId(null);
    }
  }

  return (
    <section className="space-y-3" aria-labelledby="endpoints-heading">
      <div className="flex items-center justify-between">
        <h2 id="endpoints-heading" className="text-lg font-medium text-zinc-100">
          Endpoints
        </h2>
        <div className="flex flex-wrap gap-2">
          <button type="button" className="btn-secondary" onClick={() => setImporting(true)}>
            <FileCode2 className="h-4 w-4" aria-hidden />
            Import from OpenAPI
          </button>
          <Link href="/onboarding" className="btn-secondary">
            <Plus className="h-4 w-4" aria-hidden />
            New endpoint
          </Link>
        </div>
      </div>
      <PayoutRequiredBanner info={payout409} onJumpToPayout={onJumpToPayout} />
      <ErrorBanner message={error} />
      {endpoints.length === 0 ? (
        <div className="card p-8 text-center text-sm text-zinc-400">
          No endpoints yet.{" "}
          <Link href="/onboarding" className="text-kas-400 hover:underline">
            Register your first API
          </Link>
          .
        </div>
      ) : (
        <ul className="grid grid-cols-[minmax(0,1fr)] gap-3">
          {endpoints.map((endpoint) => (
            <li key={endpoint.id} className="card min-w-0 p-4">
              <div className="flex min-w-0 flex-wrap items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="min-w-0 break-words font-medium text-zinc-100">{endpoint.name}</h3>
                    <StatusBadge status={endpoint.is_active ? "active" : "inactive"} />
                    {settlementRouteLabel(endpoint) ? (
                      <span
                        className={
                          "badge " +
                          (settlementRouteLabel(endpoint) === "Direct L1"
                            ? "border-kas-700 bg-kas-900/40 text-kas-300"
                            : "border-sky-800 bg-sky-500/10 text-sky-300")
                        }
                        data-settlement-route={settlementRouteLabel(endpoint)}
                        title={SETTLEMENT_DESCRIPTION}
                      >
                        {settlementRouteLabel(endpoint)}
                      </span>
                    ) : endpoint.pricing_mode === "metered" || endpoint.price_currency === "USD" ? (
                      <span className="badge border-zinc-700 bg-zinc-900 text-zinc-400" data-settlement-route="per-quote" title={SETTLEMENT_DESCRIPTION}>
                        Direct L1
                      </span>
                    ) : null}
                    {endpoint.listing_type === "agent" ? <span className="badge border-kas-800 bg-kas-500/10 text-kas-300">Agent</span> : null}
                    {endpoint.listing_type === "agent" && !endpoint.is_public_listed ? <span className="badge border-zinc-700 bg-zinc-900 text-zinc-400">private</span> : null}
                    {endpoint.is_public_listed ? <span className="badge border-zinc-700 bg-zinc-900 text-zinc-400">listed</span> : null}
                    {endpoint.prepaid_only ? <span className="badge border-kas-800 bg-kas-500/10 text-kas-300">prepaid only</span> : null}
                    {endpoint.channels_enabled ? <span className="badge border-amber-800 bg-amber-950/50 text-amber-300">{IS_TESTNET ? "Payment channels (Testnet)" : "Payment channels"}</span> : null}
                    {endpoint.private_402_enabled ? <span className="badge border-violet-800 bg-violet-500/10 text-violet-300">Private 402</span> : null}
                    {endpoint.free_trial_calls > 0 ? (
                      <span className="badge border-emerald-800 bg-emerald-500/10 text-emerald-300" title={`${endpoint.trial_daily_cap} trial calls per day across all buyers`}>
                        {endpoint.free_trial_calls} free {endpoint.free_trial_calls === 1 ? "call" : "calls"}
                      </span>
                    ) : null}
                    <ReputationChip reputation={endpoint.reputation} />
                    <NodeHealthBadge health={endpoint.node_health} />
                    {endpoint.category ? <span className="badge border-zinc-700 bg-zinc-900 text-zinc-400">{endpoint.category}</span> : null}
                    {(endpoint.agent_roles ?? []).map((role) => (
                      <span key={role} className="badge border-sky-800 bg-sky-500/10 text-sky-300" title={ROLE_LABELS[role] ?? "Agent role"}>{role}</span>
                    ))}
                  </div>
                  {isProfileOnlyAgent(endpoint) ? (
                    <p className="mt-2 text-sm text-zinc-400" data-endpoint-profile-only="">Profile only. This agent is not charged through KasGate.</p>
                  ) : (
                    <>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <code className="max-w-full overflow-x-auto rounded border border-zinc-800 bg-zinc-950 px-2 py-1 font-mono text-xs text-kas-300">{endpoint.proxy_url}</code>
                    <CopyButton value={endpoint.proxy_url} label="Copy" />
                  </div>
                  <p className="mt-2 text-xs text-zinc-400" data-endpoint-platform-fee="">
                    {SETTLEMENT_DESCRIPTION}{" "}
                    <Link href="/legal/fees#gatekeeper" className="text-kas-300 underline underline-offset-2">
                      Fee details
                    </Link>
                  </p>
                  <p className="mt-2 flex items-center gap-1 truncate font-mono text-xs text-zinc-500">
                    <ExternalLink className="h-3 w-3 shrink-0" aria-hidden />
                    {endpoint.upstream_url}
                  </p>
                      </>
                  )}
                </div>
                {isProfileOnlyAgent(endpoint) ? (
                  null
                ) : (
                  <>
                <div className="ml-auto min-w-0 max-w-full text-right [overflow-wrap:anywhere]">
                  <div className="font-mono text-lg font-semibold text-zinc-100">{listedPrice(endpoint).primary}</div>
                  <div className="font-mono text-xs text-zinc-500">{endpoint.pricing_mode === "metered" ? "billed from prepaid" : `${listedPrice(endpoint).secondary} / call`}</div>
                  <div className="mt-1 font-mono text-xs text-zinc-500">{endpoint.allowed_methods.join(" · ")}</div>
                </div>
                  </>
                )}
              </div>
              <div className="mt-3 flex flex-wrap gap-2 border-t border-zinc-800 pt-3">
                <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => { setFormError(null); setEditing(endpoint); }} disabled={busyId === endpoint.id}>
                  <Pencil className="h-3.5 w-3.5" aria-hidden />
                  Edit
                </button>
                {endpoint.listing_type === "agent" ? (
                  <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => void toggleVisibility(endpoint)} disabled={busyId === endpoint.id} data-endpoint-toggle-visibility="">
                    {endpointVisibility(endpoint) === "public" ? "Make private" : "Make public"}
                  </button>
                ) : null}
                {endpoint.is_active ? (
                  <button type="button" className="btn-danger px-3 py-1.5 text-xs" onClick={() => void deactivate(endpoint)} disabled={busyId === endpoint.id}>
                    <Ban className="h-3.5 w-3.5" aria-hidden />
                    Deactivate
                  </button>
                ) : (
                  <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => void reactivate(endpoint)} disabled={busyId === endpoint.id}>
                    <RotateCcw className="h-3.5 w-3.5" aria-hidden />
                    Reactivate
                  </button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}

      {editing ? (
        <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/70 p-4 backdrop-blur-sm" role="dialog" aria-modal="true" aria-label={`Edit ${editing.name}`}>
          <div className="card mt-8 w-full max-w-2xl bg-zinc-950 p-6">
            <div className="mb-4 flex items-center justify-between">
              <h3 className="text-lg font-medium text-zinc-100">Edit endpoint</h3>
              <button type="button" className="btn-ghost px-2 py-1" onClick={() => setEditing(null)} aria-label="Close">
                <X className="h-4 w-4" aria-hidden />
              </button>
            </div>
            <EndpointForm
              key={editing.id}
              mode="edit"
              initial={editing}
              busy={busyId === editing.id}
              error={formError}
              onCancel={() => setEditing(null)}
              onSubmit={(payload) => void save(editing, payload)}
            />
          </div>
        </div>
      ) : null}

      {importing ? <OpenApiImport onClose={() => setImporting(false)} onImported={onChanged} onUnauthorized={onUnauthorized} /> : null}
    </section>
  );
}
