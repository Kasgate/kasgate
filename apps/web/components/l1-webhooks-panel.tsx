"use client";

import {
  Activity,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  KeyRound,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Send,
  Trash2,
  X,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { IS_TESTNET } from "@/lib/config";
import {
  L1_WEBHOOK_EVENTS,
  L1_WEBHOOK_MIN_CONFIRMATIONS_MAX,
  L1_WEBHOOK_MIN_CONFIRMATIONS_MIN,
  formatSompiAsKas,
  isValidKaspaL1Address,
  isValidL1WebhookTargetUrl,
  parsePaymentRequiredHeader,
  truncateMiddle,
  type L1WebhookBillingMode,
  type L1WebhookCreateResponse,
  type L1WebhookDeliveriesResponse,
  type L1WebhookDelivery,
  type L1WebhookEventType,
  type L1WebhookLimits,
  type L1WebhookSubscription,
  type L1WebhookSubscriptionsResponse,
  type L1WebhookTestResponse,
  type ParsedPaymentRequired,
} from "@/lib/l1-webhooks";
import { CopyButton } from "./copy-button";
import { ErrorBanner, Spinner } from "./ui";

interface L1WebhooksPanelProps {
  reloadKey: number;
  onUnauthorized?: () => void;
}

const EVENT_LABELS: Record<L1WebhookEventType, string> = {
  "utxo.incoming": "Incoming UTXO",
  "utxo.outgoing": "Outgoing UTXO",
  "utxo.confirmed": "Confirmed UTXO",
};

function formatDateTime(value: string | null | undefined): string {
  if (!value) return "None";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function statusBadgeClass(status: string): string {
  const s = status.toLowerCase();
  if (s === "active" || s === "delivered" || s === "succeeded") {
    return "border-kas-700/80 bg-kas-950/60 text-kas-300";
  }
  if (s === "paused" || s === "pending" || s === "delivering" || s === "retrying") {
    return "border-amber-700/80 bg-amber-950/50 text-amber-300";
  }
  return "border-red-800/80 bg-red-950/50 text-red-300";
}

function statusLabel(status: string): string {
  const s = status.toLowerCase();
  if (s === "active") return "Active";
  if (s === "paused") return "Paused";
  if (s === "expired") return "Expired";
  if (s === "delivered" || s === "succeeded") return "Delivered";
  if (s === "failed" || s === "dead") return "Failed";
  if (s === "pending") return "Pending";
  return status;
}

export function L1WebhooksPanel({ reloadKey, onUnauthorized }: L1WebhooksPanelProps) {
  const [subscriptions, setSubscriptions] = useState<L1WebhookSubscription[]>([]);
  const [limits, setLimits] = useState<L1WebhookLimits | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Create form state
  const [address, setAddress] = useState("");
  const [targetUrl, setTargetUrl] = useState("");
  const [selectedEvents, setSelectedEvents] = useState<L1WebhookEventType[]>([
    "utxo.incoming",
    "utxo.confirmed",
  ]);
  const [minConfirmations, setMinConfirmations] = useState("1");
  const [billingMode, setBillingMode] = useState<L1WebhookBillingMode>("402");
  const [prepaidToken, setPrepaidToken] = useState("");
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  // HTTP 402 inline payment prompt state
  const [paymentChallenge, setPaymentChallenge] = useState<ParsedPaymentRequired | null>(null);
  const [paymentSignature, setPaymentSignature] = useState("");

  // One time signing secret banner
  const [revealedSecret, setRevealedSecret] = useState<{
    secret: string;
    subscriptionId: string;
    address: string;
  } | null>(null);

  // Per subscription action states
  const [busySubId, setBusySubId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [testFeedback, setTestFeedback] = useState<Record<string, { ok: boolean; text: string }>>({});

  // Expandable deliveries logs
  const [expandedSubId, setExpandedSubId] = useState<string | null>(null);
  const [deliveriesBySub, setDeliveriesBySub] = useState<Record<string, L1WebhookDelivery[]>>({});
  const [deliveriesLoadingId, setDeliveriesLoadingId] = useState<string | null>(null);
  const [deliveriesErrorBySub, setDeliveriesErrorBySub] = useState<Record<string, string>>({});

  const loadSubscriptions = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<L1WebhookSubscriptionsResponse>("/api/l1-webhooks/subscriptions");
      setSubscriptions(Array.isArray(res?.subscriptions) ? res.subscriptions : []);
      setLimits(res?.limits ?? null);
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
    void loadSubscriptions();
  }, [loadSubscriptions, reloadKey]);

  function toggleEvent(ev: L1WebhookEventType) {
    setSelectedEvents((prev) =>
      prev.includes(ev) ? prev.filter((item) => item !== ev) : [...prev, ev],
    );
  }

  async function submitCreate(signatureOverride?: string) {
    setFormError(null);
    const trimmedAddress = address.trim().toLowerCase();
    const trimmedUrl = targetUrl.trim();
    const parsedConf = Number(minConfirmations.trim());

    if (!isValidKaspaL1Address(trimmedAddress, IS_TESTNET)) {
      setFormError(
        IS_TESTNET
          ? "Enter a valid kaspatest: address for Testnet 10."
          : "Enter a valid kaspa: address for Mainnet.",
      );
      return;
    }
    if (!isValidL1WebhookTargetUrl(trimmedUrl)) {
      setFormError("Target URL must start with https:// and include a valid hostname.");
      return;
    }
    if (selectedEvents.length === 0) {
      setFormError("Select at least one UTXO event.");
      return;
    }
    if (
      !Number.isInteger(parsedConf) ||
      parsedConf < L1_WEBHOOK_MIN_CONFIRMATIONS_MIN ||
      parsedConf > L1_WEBHOOK_MIN_CONFIRMATIONS_MAX
    ) {
      setFormError(
        `Minimum confirmations must be a whole number from ${L1_WEBHOOK_MIN_CONFIRMATIONS_MIN} to ${L1_WEBHOOK_MIN_CONFIRMATIONS_MAX}.`,
      );
      return;
    }

    setCreating(true);
    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      const trimmedPrepaid = prepaidToken.trim();
      if (trimmedPrepaid) headers["X-KasGate-Prepaid"] = trimmedPrepaid;
      const sig = (signatureOverride ?? "").trim();
      if (sig) headers["PAYMENT-SIGNATURE"] = sig;

      const response = await fetch("/api/l1-webhooks/subscriptions", {
        method: "POST",
        headers,
        body: JSON.stringify({
          address: trimmedAddress,
          target_url: trimmedUrl,
          events: selectedEvents,
          min_confirmations: parsedConf,
          billing_mode: billingMode,
        }),
        credentials: "same-origin",
        cache: "no-store",
      });

      if (response.status === 401) {
        onUnauthorized?.();
        return;
      }

      const text = await response.text();
      let parsed: unknown = null;
      if (text) {
        try {
          parsed = JSON.parse(text);
        } catch {
          parsed = null;
        }
      }

      if (response.status === 402) {
        const challenge = parsePaymentRequiredHeader(response.headers.get("payment-required"), parsed);
        setPaymentChallenge(challenge);
        return;
      }

      if (!response.ok) {
        const errObj = parsed && typeof parsed === "object" ? (parsed as { error?: unknown }) : null;
        const msg =
          typeof errObj?.error === "string" && errObj.error.trim()
            ? errObj.error
            : `Could not create subscription (HTTP ${response.status}).`;
        setFormError(msg);
        return;
      }

      const created = parsed as L1WebhookCreateResponse;
      if (created?.signing_secret) {
        setRevealedSecret({
          secret: created.signing_secret,
          subscriptionId: created.subscription?.id ?? "",
          address: created.subscription?.address ?? trimmedAddress,
        });
      }
      setPaymentChallenge(null);
      setPaymentSignature("");
      setAddress("");
      setTargetUrl("");
      setMinConfirmations("1");
      await loadSubscriptions();
    } catch {
      setFormError("Network error while creating subscription. Check your connection and try again.");
    } finally {
      setCreating(false);
    }
  }

  async function toggleStatus(sub: L1WebhookSubscription) {
    const nextStatus = sub.status === "active" ? "paused" : "active";
    setBusySubId(sub.id);
    setError(null);
    try {
      await apiFetch<L1WebhookSubscription>(`/api/l1-webhooks/subscriptions/${encodeURIComponent(sub.id)}`, {
        method: "PATCH",
        body: { status: nextStatus },
      });
      await loadSubscriptions();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized?.();
        return;
      }
      setError(errorMessage(err));
    } finally {
      setBusySubId(null);
    }
  }

  async function deleteSubscription(subId: string) {
    setBusySubId(subId);
    setError(null);
    try {
      await apiFetch<void>(`/api/l1-webhooks/subscriptions/${encodeURIComponent(subId)}`, {
        method: "DELETE",
      });
      setConfirmDeleteId(null);
      if (expandedSubId === subId) setExpandedSubId(null);
      await loadSubscriptions();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized?.();
        return;
      }
      setError(errorMessage(err));
    } finally {
      setBusySubId(null);
    }
  }

  async function sendTestEvent(subId: string) {
    setBusySubId(subId);
    setTestFeedback((prev) => {
      const next = { ...prev };
      delete next[subId];
      return next;
    });
    try {
      const res = await apiFetch<L1WebhookTestResponse>(
        `/api/l1-webhooks/subscriptions/${encodeURIComponent(subId)}/test`,
        { method: "POST" },
      );
      const delivery = res?.delivery;
      const statusText = delivery
        ? `Test event ${statusLabel(delivery.status)}${delivery.last_http_status ? ` (HTTP ${delivery.last_http_status})` : ""}`
        : "Test event sent";
      setTestFeedback((prev) => ({ ...prev, [subId]: { ok: true, text: statusText } }));
      if (expandedSubId === subId) {
        await fetchDeliveries(subId);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized?.();
        return;
      }
      setTestFeedback((prev) => ({ ...prev, [subId]: { ok: false, text: errorMessage(err) } }));
    } finally {
      setBusySubId(null);
    }
  }

  const fetchDeliveries = useCallback(
    async (subId: string) => {
      setDeliveriesLoadingId(subId);
      setDeliveriesErrorBySub((prev) => {
        const next = { ...prev };
        delete next[subId];
        return next;
      });
      try {
        const res = await apiFetch<L1WebhookDeliveriesResponse>(
          `/api/l1-webhooks/subscriptions/${encodeURIComponent(subId)}/deliveries?limit=25`,
        );
        setDeliveriesBySub((prev) => ({
          ...prev,
          [subId]: Array.isArray(res?.deliveries) ? res.deliveries : [],
        }));
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          onUnauthorized?.();
          return;
        }
        setDeliveriesErrorBySub((prev) => ({ ...prev, [subId]: errorMessage(err) }));
      } finally {
        setDeliveriesLoadingId(null);
      }
    },
    [onUnauthorized],
  );

  function toggleDeliveries(subId: string) {
    if (expandedSubId === subId) {
      setExpandedSubId(null);
      return;
    }
    setExpandedSubId(subId);
    void fetchDeliveries(subId);
  }

  const addressPlaceholder = IS_TESTNET
    ? "kaspatest:qz0s... (Testnet 10 address)"
    : "kaspa:qz0s... (Mainnet address)";

  return (
    <section
      className="card min-w-0 space-y-6 p-5"
      data-testid="l1-webhooks-panel"
      aria-label="Real time Kaspa L1 webhooks"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Activity className="h-4 w-4 text-kas-400" aria-hidden />
            <h2 className="text-lg font-medium text-zinc-100">Real time Kaspa L1 webhooks</h2>
            <span className="badge border-kas-800 bg-kas-950/60 font-mono text-[11px] text-kas-300">
              {IS_TESTNET ? "Testnet 10" : "Mainnet"}
            </span>
          </div>
          <p className="mt-1 text-xs text-zinc-400">
            Receive signed HTTPS webhooks whenever UTXOs arrive, leave, or reach confirmations on a watched Kaspa address.{" "}
            <Link href="/docs/kaspa-l1" className="text-kas-300 hover:underline">
              Signature verification and event docs
            </Link>
          </p>
        </div>
        <button
          type="button"
          className="btn-secondary whitespace-nowrap text-xs"
          onClick={() => void loadSubscriptions()}
          disabled={loading}
        >
          <RefreshCw className={"h-3.5 w-3.5" + (loading ? " animate-spin" : "")} aria-hidden />
          Refresh
        </button>
      </div>

      {limits ? (
        <div className="grid min-w-0 gap-2 sm:grid-cols-4" data-testid="l1-webhooks-limits">
          <div className="rounded-lg border border-zinc-800 bg-zinc-950/70 px-3 py-2">
            <p className="text-[11px] text-zinc-500">Active limit</p>
            <p className="mt-0.5 font-mono text-sm text-zinc-100">{limits.max_active} subscriptions</p>
          </div>
          <div className="rounded-lg border border-zinc-800 bg-zinc-950/70 px-3 py-2">
            <p className="text-[11px] text-zinc-500">Subscription fee</p>
            <p className="mt-0.5 font-mono text-sm text-kas-300">
              {formatSompiAsKas(limits.create_fee_sompi)}
            </p>
          </div>
          <div className="rounded-lg border border-zinc-800 bg-zinc-950/70 px-3 py-2">
            <p className="text-[11px] text-zinc-500">Billing window</p>
            <p className="mt-0.5 font-mono text-sm text-zinc-100">{limits.window_days} days</p>
          </div>
          <div className="rounded-lg border border-zinc-800 bg-zinc-950/70 px-3 py-2">
            <p className="text-[11px] text-zinc-500">Included quota</p>
            <p className="mt-0.5 font-mono text-sm text-zinc-100">
              {limits.deliveries_quota.toLocaleString()} deliveries
            </p>
          </div>
        </div>
      ) : null}

      {error ? <ErrorBanner message={error} /> : null}

      {revealedSecret ? (
        <div
          className="rounded-xl border border-kas-700/80 bg-kas-950/50 p-4 space-y-3"
          role="status"
          data-testid="l1-webhook-secret-banner"
        >
          <div className="flex items-start justify-between gap-3">
            <div className="flex items-start gap-2.5 min-w-0">
              <KeyRound className="mt-0.5 h-4 w-4 flex-none text-kas-300" aria-hidden />
              <div className="min-w-0">
                <p className="text-sm font-medium text-kas-200">
                  Save your webhook signing secret now
                </p>
                <p className="mt-0.5 text-xs text-zinc-300">
                  This signing secret is shown once and cannot be retrieved later. Store it in your server environment to verify the{" "}
                  <code className="font-mono text-kas-300">X-KasGate-Signature</code> header.
                </p>
              </div>
            </div>
            <button
              type="button"
              onClick={() => setRevealedSecret(null)}
              aria-label="Dismiss signing secret"
              className="rounded-md p-1 text-zinc-400 hover:bg-zinc-900 hover:text-zinc-100"
            >
              <X className="h-4 w-4" aria-hidden />
            </button>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-kas-800/80 bg-zinc-950 px-3 py-2">
            <code
              className="min-w-0 flex-1 break-all font-mono text-xs text-kas-300"
              data-testid="l1-webhook-secret-value"
            >
              {revealedSecret.secret}
            </code>
            <CopyButton value={revealedSecret.secret} label="Copy secret" />
          </div>
        </div>
      ) : null}

      {unavailable ? (
        <div className="rounded-xl border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
          Kaspa L1 webhook subscriptions are not yet enabled on this gateway instance. Check back shortly or review the{" "}
          <Link href="/docs/kaspa-l1" className="text-kas-300 hover:underline">
            Kaspa L1 integration docs
          </Link>
          .
        </div>
      ) : (
        <>
          <form
            className="space-y-4 rounded-xl border border-zinc-800 bg-zinc-950/60 p-4"
            onSubmit={(e) => {
              e.preventDefault();
              void submitCreate();
            }}
            data-testid="l1-webhook-create-form"
          >
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-medium text-zinc-100">Create L1 webhook subscription</h3>
              <span className="text-[11px] text-zinc-500">HTTPS targets only</span>
            </div>

            <div className="grid min-w-0 gap-3 sm:grid-cols-2">
              <label className="block min-w-0 space-y-1">
                <span className="text-xs text-zinc-300">Watched Kaspa address</span>
                <input
                  type="text"
                  value={address}
                  onChange={(e) => setAddress(e.target.value)}
                  placeholder={addressPlaceholder}
                  className="input w-full font-mono text-xs"
                  data-testid="l1-webhook-address-input"
                  required
                />
              </label>

              <label className="block min-w-0 space-y-1">
                <span className="text-xs text-zinc-300">Target URL</span>
                <input
                  type="url"
                  value={targetUrl}
                  onChange={(e) => setTargetUrl(e.target.value)}
                  placeholder="https://api.example.com/webhooks/kaspa"
                  className="input w-full font-mono text-xs"
                  data-testid="l1-webhook-url-input"
                  required
                />
              </label>
            </div>

            <fieldset className="space-y-2">
              <legend className="text-xs text-zinc-300">Events</legend>
              <div className="flex flex-wrap gap-2">
                {L1_WEBHOOK_EVENTS.map((ev) => {
                  const checked = selectedEvents.includes(ev);
                  return (
                    <label
                      key={ev}
                      className={
                        "inline-flex min-h-[38px] cursor-pointer items-center gap-2 rounded-lg border px-3 py-1.5 text-xs transition " +
                        (checked
                          ? "border-kas-700 bg-kas-950/50 text-kas-200"
                          : "border-zinc-800 bg-zinc-950 text-zinc-400 hover:border-zinc-700")
                      }
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleEvent(ev)}
                        className="accent-emerald-500"
                        data-testid={"l1-event-" + ev}
                      />
                      <span className="font-mono">{ev}</span>
                      <span className="text-zinc-500">{EVENT_LABELS[ev]}</span>
                    </label>
                  );
                })}
              </div>
            </fieldset>

            <div className="grid min-w-0 gap-3 sm:grid-cols-3">
              <label className="block min-w-0 space-y-1">
                <span className="text-xs text-zinc-300">Min confirmations (1 to 1000)</span>
                <input
                  type="number"
                  min={L1_WEBHOOK_MIN_CONFIRMATIONS_MIN}
                  max={L1_WEBHOOK_MIN_CONFIRMATIONS_MAX}
                  step={1}
                  value={minConfirmations}
                  onChange={(e) => setMinConfirmations(e.target.value)}
                  className="input w-full font-mono text-xs"
                  data-testid="l1-webhook-confirmations-input"
                  required
                />
              </label>

              <label className="block min-w-0 space-y-1">
                <span className="text-xs text-zinc-300">Billing mode</span>
                <select
                  value={billingMode}
                  onChange={(e) => setBillingMode(e.target.value as L1WebhookBillingMode)}
                  className="input w-full text-xs"
                  data-testid="l1-webhook-billing-select"
                >
                  <option value="402">HTTP 402 pay on create</option>
                  <option value="prepaid">Prepaid credit token</option>
                </select>
              </label>

              <label className="block min-w-0 space-y-1">
                <span className="text-xs text-zinc-300">Prepaid token (optional)</span>
                <input
                  type="password"
                  value={prepaidToken}
                  onChange={(e) => setPrepaidToken(e.target.value)}
                  placeholder="X-KasGate-Prepaid token"
                  className="input w-full font-mono text-xs"
                  data-testid="l1-webhook-prepaid-input"
                />
              </label>
            </div>

            {formError ? <ErrorBanner message={formError} /> : null}

            {paymentChallenge ? (
              <div
                className="space-y-3 rounded-xl border border-amber-700/70 bg-amber-950/30 p-4"
                data-testid="l1-webhook-402-prompt"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="text-sm font-medium text-amber-200">
                      HTTP 402 Payment Required
                    </p>
                    <p className="mt-0.5 text-xs text-zinc-300">
                      Complete the KAS payment challenge below, then paste the signed{" "}
                      <code className="font-mono text-amber-200">PAYMENT-SIGNATURE</code> header to finish creating this subscription.
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => setPaymentChallenge(null)}
                    aria-label="Close payment prompt"
                    className="rounded-md p-1 text-zinc-400 hover:bg-zinc-900 hover:text-zinc-100"
                  >
                    <X className="h-4 w-4" aria-hidden />
                  </button>
                </div>

                <div className="grid min-w-0 gap-2 sm:grid-cols-2">
                  {paymentChallenge.amountSompi ? (
                    <div className="rounded-lg border border-zinc-800 bg-zinc-950/80 px-3 py-2">
                      <p className="text-[11px] text-zinc-500">Required amount</p>
                      <p className="font-mono text-xs text-kas-300">
                        {formatSompiAsKas(paymentChallenge.amountSompi)} ({paymentChallenge.amountSompi} sompi)
                      </p>
                    </div>
                  ) : null}
                  {paymentChallenge.payTo ? (
                    <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/80 px-3 py-2">
                      <p className="text-[11px] text-zinc-500">Pay to address</p>
                      <div className="mt-0.5 flex min-w-0 items-center justify-between gap-2">
                        <code className="min-w-0 flex-1 truncate font-mono text-xs text-zinc-200">
                          {paymentChallenge.payTo}
                        </code>
                        <CopyButton value={paymentChallenge.payTo} label="Copy" />
                      </div>
                    </div>
                  ) : null}
                </div>

                {paymentChallenge.raw ? (
                  <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-[11px] text-zinc-500">PAYMENT-REQUIRED</span>
                      <CopyButton value={paymentChallenge.raw} label="Copy challenge" />
                    </div>
                    <p className="mt-1 break-all font-mono text-[11px] text-zinc-300">
                      {paymentChallenge.raw}
                    </p>
                  </div>
                ) : null}

                <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
                  <label className="block min-w-0 flex-1 space-y-1">
                    <span className="text-xs text-zinc-300">PAYMENT-SIGNATURE header value</span>
                    <input
                      type="text"
                      value={paymentSignature}
                      onChange={(e) => setPaymentSignature(e.target.value)}
                      placeholder="Paste PAYMENT-SIGNATURE proof"
                      className="input w-full font-mono text-xs"
                      data-testid="l1-webhook-payment-signature-input"
                    />
                  </label>
                  <button
                    type="button"
                    className="btn-primary whitespace-nowrap text-xs"
                    disabled={creating || !paymentSignature.trim()}
                    onClick={() => void submitCreate(paymentSignature)}
                    data-testid="l1-webhook-402-retry-btn"
                  >
                    {creating ? "Verifying..." : "Submit with payment signature"}
                  </button>
                </div>
              </div>
            ) : null}

            <div className="flex flex-wrap items-center justify-between gap-3">
              <p className="text-xs text-zinc-500">
                Pay with a prepaid token or settle via HTTP 402 when prompted.
              </p>
              <button
                type="submit"
                className="btn-primary whitespace-nowrap text-xs"
                disabled={creating}
                data-testid="l1-webhook-create-btn"
              >
                <Plus className="h-3.5 w-3.5" aria-hidden />
                {creating ? "Creating..." : "Create subscription"}
              </button>
            </div>
          </form>

          <div className="space-y-3" data-testid="l1-webhooks-list">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-medium text-zinc-200">
                Subscriptions ({subscriptions.length})
              </h3>
            </div>

            {loading ? (
              <div className="flex items-center gap-2 py-6 text-sm text-zinc-400">
                <Spinner />
                Loading subscriptions...
              </div>
            ) : subscriptions.length === 0 ? (
              <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-950/40 p-6 text-center text-sm text-zinc-400">
                No Kaspa L1 webhook subscriptions yet. Create one above to stream UTXO events to your HTTPS endpoint.
              </div>
            ) : (
              <ul className="space-y-3">
                {subscriptions.map((sub) => {
                  const isBusy = busySubId === sub.id;
                  const isExpanded = expandedSubId === sub.id;
                  const deliveries = deliveriesBySub[sub.id] ?? [];
                  const delivError = deliveriesErrorBySub[sub.id];
                  const feedback = testFeedback[sub.id];

                  return (
                    <li
                      key={sub.id}
                      className="min-w-0 rounded-xl border border-zinc-800 bg-zinc-950/70 p-4 space-y-3"
                      data-testid={"l1-sub-" + sub.id}
                    >
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0 flex-1 space-y-1.5">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className={"badge text-[11px] " + statusBadgeClass(sub.status)}>
                              {statusLabel(sub.status)}
                            </span>
                            <span className="badge border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-300">
                              {sub.billing_mode}
                            </span>
                            <span className="text-xs text-zinc-400">
                              {sub.min_confirmations} conf min
                            </span>
                            {sub.consecutive_failures > 0 ? (
                              <span className="inline-flex items-center gap-1 rounded-full border border-red-800/80 bg-red-950/50 px-2 py-0.5 text-[11px] text-red-300">
                                <AlertTriangle className="h-3 w-3" aria-hidden />
                                {sub.consecutive_failures} consecutive failures
                              </span>
                            ) : null}
                          </div>

                          <div className="flex flex-wrap items-center gap-2 min-w-0">
                            <code
                              className="font-mono text-xs text-kas-300 break-all"
                              title={sub.address}
                            >
                              {truncateMiddle(sub.address, 18, 10)}
                            </code>
                            <CopyButton value={sub.address} label="Copy address" />
                          </div>

                          <p className="break-all font-mono text-xs text-zinc-300" title={sub.target_url}>
                            {sub.target_url}
                          </p>

                          <div className="flex flex-wrap gap-1.5 pt-0.5">
                            {sub.events.map((ev) => (
                              <span
                                key={ev}
                                className="rounded border border-zinc-800 bg-zinc-900/90 px-2 py-0.5 font-mono text-[11px] text-zinc-300"
                              >
                                {ev}
                              </span>
                            ))}
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            className="btn-secondary whitespace-nowrap text-xs"
                            disabled={isBusy}
                            onClick={() => void toggleStatus(sub)}
                            data-testid={"l1-toggle-" + sub.id}
                          >
                            {sub.status === "active" ? (
                              <>
                                <Pause className="h-3.5 w-3.5" aria-hidden />
                                Pause
                              </>
                            ) : (
                              <>
                                <Play className="h-3.5 w-3.5" aria-hidden />
                                Resume
                              </>
                            )}
                          </button>

                          <button
                            type="button"
                            className="btn-secondary whitespace-nowrap text-xs"
                            disabled={isBusy}
                            onClick={() => void sendTestEvent(sub.id)}
                            data-testid={"l1-test-" + sub.id}
                          >
                            <Send className="h-3.5 w-3.5" aria-hidden />
                            Send Test Event
                          </button>

                          <button
                            type="button"
                            className="btn-secondary whitespace-nowrap text-xs"
                            onClick={() => toggleDeliveries(sub.id)}
                            data-testid={"l1-deliveries-toggle-" + sub.id}
                          >
                            {isExpanded ? (
                              <ChevronUp className="h-3.5 w-3.5" aria-hidden />
                            ) : (
                              <ChevronDown className="h-3.5 w-3.5" aria-hidden />
                            )}
                            Deliveries
                          </button>

                          {confirmDeleteId === sub.id ? (
                            <div className="inline-flex items-center gap-1.5">
                              <button
                                type="button"
                                className="rounded-lg border border-red-700 bg-red-950/70 px-2.5 py-1.5 text-xs font-medium text-red-200 hover:bg-red-900/70"
                                disabled={isBusy}
                                onClick={() => void deleteSubscription(sub.id)}
                                data-testid={"l1-confirm-delete-" + sub.id}
                              >
                                Confirm delete
                              </button>
                              <button
                                type="button"
                                className="btn-secondary text-xs"
                                disabled={isBusy}
                                onClick={() => setConfirmDeleteId(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          ) : (
                            <button
                              type="button"
                              className="rounded-lg border border-zinc-800 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-400 hover:border-red-800 hover:text-red-300"
                              disabled={isBusy}
                              onClick={() => setConfirmDeleteId(sub.id)}
                              aria-label="Delete subscription"
                              data-testid={"l1-delete-" + sub.id}
                            >
                              <Trash2 className="h-3.5 w-3.5" aria-hidden />
                            </button>
                          )}
                        </div>
                      </div>

                      <div className="grid min-w-0 gap-2 border-t border-zinc-800/80 pt-3 text-xs text-zinc-400 sm:grid-cols-3">
                        <div>
                          <span className="text-zinc-500">Deliveries: </span>
                          <span className="font-mono text-zinc-200">
                            {sub.deliveries_used.toLocaleString()} / {sub.deliveries_quota.toLocaleString()}
                          </span>
                        </div>
                        <div>
                          <span className="text-zinc-500">Paid until: </span>
                          <span className="font-mono text-zinc-200">{formatDateTime(sub.paid_until)}</span>
                        </div>
                        <div>
                          <span className="text-zinc-500">Last polled: </span>
                          <span className="font-mono text-zinc-200">{formatDateTime(sub.last_polled_at)}</span>
                        </div>
                      </div>

                      {feedback ? (
                        <div
                          className={
                            "rounded-lg border px-3 py-2 text-xs " +
                            (feedback.ok
                              ? "border-kas-800/80 bg-kas-950/40 text-kas-200"
                              : "border-red-800/80 bg-red-950/40 text-red-200")
                          }
                          data-testid={"l1-test-feedback-" + sub.id}
                        >
                          {feedback.text}
                        </div>
                      ) : null}

                      {isExpanded ? (
                        <div
                          className="space-y-2 rounded-lg border border-zinc-800 bg-zinc-950 p-3"
                          data-testid="l1-webhook-deliveries"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <p className="text-xs font-medium text-zinc-200">Recent deliveries</p>
                            <button
                              type="button"
                              className="text-xs text-kas-300 hover:underline"
                              onClick={() => void fetchDeliveries(sub.id)}
                              disabled={deliveriesLoadingId === sub.id}
                            >
                              Reload
                            </button>
                          </div>

                          {deliveriesLoadingId === sub.id ? (
                            <div className="flex items-center gap-2 py-3 text-xs text-zinc-400">
                              <Spinner />
                              Loading deliveries...
                            </div>
                          ) : delivError ? (
                            <ErrorBanner message={delivError} />
                          ) : deliveries.length === 0 ? (
                            <p className="py-2 text-xs text-zinc-500">
                              No deliveries recorded yet for this subscription.
                            </p>
                          ) : (
                            <ul className="divide-y divide-zinc-800/80">
                              {deliveries.map((d) => (
                                <li
                                  key={d.id}
                                  className="py-2.5 text-xs space-y-1"
                                  data-testid={"l1-delivery-" + d.id}
                                >
                                  <div className="flex flex-wrap items-center justify-between gap-2">
                                    <div className="flex flex-wrap items-center gap-2">
                                      <span className={"badge text-[11px] " + statusBadgeClass(d.status)}>
                                        {statusLabel(d.status)}
                                      </span>
                                      <span className="font-mono text-zinc-200">{d.event_type}</span>
                                      {d.last_http_status !== null ? (
                                        <span className="font-mono text-zinc-400">
                                          HTTP {d.last_http_status}
                                        </span>
                                      ) : null}
                                      <span className="text-zinc-500">
                                        {d.attempts} {d.attempts === 1 ? "attempt" : "attempts"}
                                      </span>
                                    </div>
                                    <span className="font-mono text-[11px] text-zinc-500">
                                      {formatDateTime(d.delivered_at ?? d.created_at)}
                                    </span>
                                  </div>
                                  {d.last_error ? (
                                    <p className="break-all font-mono text-[11px] text-red-300">
                                      {d.last_error}
                                    </p>
                                  ) : null}
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </>
      )}
    </section>
  );
}
