"use client";

import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Download,
  ExternalLink,
  HelpCircle,
  Loader2,
  Radio,
  RotateCcw,
  ShieldCheck,
  Store,
  Terminal,
  X,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import {
  GUIDED_ONBOARDING_STEPS,
  GUIDED_SETUP_SUPPORT_EMAIL,
  WOOCOMMERCE_PAIRING_PLUGIN_URL,
  buildApprovalPayload,
  canMutateWizard,
  canPromoteToMainnet,
  extractRollbackSummary,
  formatDiffValue,
  formatPairingCountdown,
  isHaltedForHumanHandoff,
  isValidOnboardingSessionId,
  mergeSessionUpdate,
  resolveCurrentStep,
  type GuidedOnboardingRollbackResult,
  type GuidedOnboardingSession,
  type GuidedOnboardingStepNumber,
} from "@/lib/guided-onboarding";
import { CopyButton } from "./copy-button";
import { ErrorBanner } from "./ui";

type StreamMode = "connecting" | "live" | "polling";

function formatLocalTimestamp(ts: string): string {
  const parsed = Date.parse(ts);
  if (!Number.isFinite(parsed)) return ts;
  try {
    return new Date(parsed).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return ts;
  }
}

function statusPillClasses(status: string): string {
  const normalized = status.toLowerCase();
  if (normalized === "ok" || normalized === "success" || normalized === "succeeded" || normalized === "completed") {
    return "border-kas-700/60 bg-kas-900/40 text-kas-300";
  }
  if (normalized === "failed" || normalized === "error" || normalized === "halted") {
    return "border-red-800/70 bg-red-950/60 text-red-300";
  }
  if (normalized === "pending" || normalized === "pending_approval" || normalized === "partial_rollback") {
    return "border-amber-700/70 bg-amber-950/50 text-amber-200";
  }
  return "border-zinc-700 bg-zinc-900 text-zinc-300";
}

function formatPlatformLabel(platform: string | null | undefined): string {
  if (!platform) return "Storefront";
  const normalized = platform.toLowerCase();
  if (normalized === "woocommerce") return "WooCommerce";
  if (normalized === "shopify") return "Shopify";
  return platform;
}

export function GuidedStoreSetupWizard({ sessionId }: { sessionId: string }) {
  const validId = useMemo(() => isValidOnboardingSessionId(sessionId), [sessionId]);
  const [session, setSession] = useState<GuidedOnboardingSession | null>(null);
  const [loading, setLoading] = useState(true);
  const [authRequired, setAuthRequired] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [streamMode, setStreamMode] = useState<StreamMode>("connecting");
  const [mobileLogOpen, setMobileLogOpen] = useState(false);

  // Step form state
  const [storeUrl, setStoreUrl] = useState("");
  const [platformChoice, setPlatformChoice] = useState<"auto" | "woocommerce" | "shopify">("auto");
  const [shopifyMode, setShopifyMode] = useState<"mode_b" | "mode_a">("mode_b");
  const [testnetTxInput, setTestnetTxInput] = useState("");

  // Modal & rollback state
  const [dismissedApprovalToken, setDismissedApprovalToken] = useState<string | null>(null);
  const [lastRollback, setLastRollback] = useState<GuidedOnboardingRollbackResult | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const pollingTimerRef = useRef<number | null>(null);

  const fetchSession = useCallback(async () => {
    if (!validId) {
      setError("Invalid setup session identifier.");
      setLoading(false);
      return;
    }
    try {
      const data = await apiFetch<GuidedOnboardingSession>(
        `/api/onboarding/sessions/${encodeURIComponent(sessionId)}`,
      );
      setSession((prev) => mergeSessionUpdate(prev, data));
      setAuthRequired(false);
      setError(null);
      if (data.store_url) {
        setStoreUrl((prev) => (prev ? prev : data.store_url ?? ""));
      }
      if (data.shopify_mode === "mode_a" || data.shopify_mode === "mode_b") {
        setShopifyMode(data.shopify_mode);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAuthRequired(true);
        setError(null);
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setLoading(false);
    }
  }, [sessionId, validId]);

  useEffect(() => {
    void fetchSession();
  }, [fetchSession]);

  // Countdown tick for WooCommerce 15 minute pairing code
  useEffect(() => {
    if (!session?.pairing_code_expires_at) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [session?.pairing_code_expires_at]);

  // Live SSE stream with automatic 2s polling fallback
  useEffect(() => {
    if (!validId || authRequired) return;

    let closed = false;
    let source: EventSource | null = null;

    const startPolling = () => {
      if (closed) return;
      setStreamMode("polling");
      if (pollingTimerRef.current !== null) return;
      pollingTimerRef.current = window.setInterval(() => {
        void fetchSession();
      }, 2000);
    };

    const stopPolling = () => {
      if (pollingTimerRef.current !== null) {
        window.clearInterval(pollingTimerRef.current);
        pollingTimerRef.current = null;
      }
    };

    if (typeof EventSource === "undefined") {
      startPolling();
      return () => {
        closed = true;
        stopPolling();
      };
    }

    try {
      source = new EventSource(`/api/onboarding/sessions/${encodeURIComponent(sessionId)}/events`);
      source.onopen = () => {
        if (closed) return;
        stopPolling();
        setStreamMode("live");
      };
      source.onmessage = (event) => {
        if (closed || !event.data) return;
        try {
          const parsed = JSON.parse(event.data) as Record<string, unknown>;
          if (parsed && typeof parsed === "object") {
            if ("session" in parsed && parsed.session && typeof parsed.session === "object") {
              setSession((prev) => mergeSessionUpdate(prev, parsed.session as Partial<GuidedOnboardingSession>));
            } else if ("id" in parsed || "state" in parsed || "action_log" in parsed) {
              setSession((prev) => mergeSessionUpdate(prev, parsed as Partial<GuidedOnboardingSession>));
            } else if ("seq" in parsed && "action_type" in parsed) {
              setSession((prev) => {
                if (!prev) return prev;
                const entry = parsed as unknown as GuidedOnboardingSession["action_log"][number];
                const exists = prev.action_log.some((item) => item.seq === entry.seq);
                if (exists) return prev;
                return { ...prev, action_log: [...prev.action_log, entry] };
              });
            }
          }
        } catch {
          void fetchSession();
        }
      };
      source.onerror = () => {
        if (closed) return;
        source?.close();
        source = null;
        startPolling();
      };
    } catch {
      startPolling();
    }

    return () => {
      closed = true;
      source?.close();
      stopPolling();
    };
  }, [authRequired, fetchSession, sessionId, validId]);

  const currentStep: GuidedOnboardingStepNumber = useMemo(
    () => (session ? resolveCurrentStep(session) : 1),
    [session],
  );

  const halted = isHaltedForHumanHandoff(session);
  const canMutate = canMutateWizard(session);
  const canPromote = canPromoteToMainnet(session);
  const rollbackSummary = useMemo(() => extractRollbackSummary(session, lastRollback), [session, lastRollback]);

  const pendingApproval = !halted ? session?.pending_approval ?? null : null;
  const approvalModalOpen =
    Boolean(pendingApproval) && pendingApproval?.approval_token !== dismissedApprovalToken;

  const activePlatform = useMemo(() => {
    const raw = session?.platform?.toLowerCase();
    if (raw === "woocommerce" || raw === "shopify") return raw;
    if (platformChoice === "woocommerce" || platformChoice === "shopify") return platformChoice;
    return null;
  }, [platformChoice, session?.platform]);

  const pairingCountdown = useMemo(
    () => formatPairingCountdown(session?.pairing_code_expires_at, nowMs),
    [nowMs, session?.pairing_code_expires_at],
  );

  async function runAction(
    action: "recon" | "verify-ownership" | "apply" | "verify-testnet" | "promote" | "rollback" | "handoff",
    payload: Record<string, unknown> = {},
  ) {
    setBusyAction(action);
    setError(null);
    try {
      const response = await apiFetch<Record<string, unknown>>(
        `/api/onboarding/sessions/${encodeURIComponent(sessionId)}/${action}`,
        {
          method: "POST",
          body: payload,
        },
      );
      if (action === "rollback") {
        setLastRollback(response as GuidedOnboardingRollbackResult);
      }
      if (response && typeof response === "object") {
        if ("session" in response && response.session && typeof response.session === "object") {
          setSession((prev) => mergeSessionUpdate(prev, response.session as Partial<GuidedOnboardingSession>));
        } else if ("id" in response || "state" in response || "action_log" in response || "handoff_reference_id" in response) {
          setSession((prev) => mergeSessionUpdate(prev, response as Partial<GuidedOnboardingSession>));
        }
      }
      await fetchSession();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAuthRequired(true);
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setBusyAction(null);
    }
  }

  async function handleApprovePendingDiff() {
    const payload = buildApprovalPayload(pendingApproval);
    if (!payload) {
      setError("Approval token is missing. Refresh the session and try again.");
      return;
    }
    await runAction("apply", payload);
  }

  if (loading) {
    return (
      <div className="mx-auto max-w-6xl px-4 py-12">
        <div className="card flex items-center gap-3 p-6 text-sm text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin text-kas-400" aria-hidden />
          Loading Guided Store Setup session
        </div>
      </div>
    );
  }

  if (authRequired) {
    return (
      <div className="mx-auto max-w-2xl px-4 py-12">
        <div className="card space-y-4 p-6">
          <h1 className="text-xl font-semibold text-zinc-50">Sign in to continue Guided Store Setup</h1>
          <p className="text-sm text-zinc-400">
            Your merchant session is required to view or modify this setup session. You can also use standard self serve onboarding at any time.
          </p>
          <div className="flex flex-wrap gap-3">
            <Link
              href={`/login?next=${encodeURIComponent(`/onboarding/assistant/${sessionId}`)}`}
              className="btn-primary min-h-[44px] px-4 text-sm"
            >
              Sign in
              <ArrowRight className="h-4 w-4" aria-hidden />
            </Link>
            <Link href="/onboarding?path=store" className="btn-secondary min-h-[44px] px-4 text-sm">
              Standard store onboarding
            </Link>
          </div>
        </div>
      </div>
    );
  }

  if (!session) {
    return (
      <div className="mx-auto max-w-2xl px-4 py-12">
        <div className="card space-y-4 p-6">
          <h1 className="text-xl font-semibold text-zinc-50">Setup session unavailable</h1>
          <ErrorBanner message={error ?? "We could not load this Guided Store Setup session."} />
          <div className="flex flex-wrap gap-3">
            <Link href="/onboarding/assistant" className="btn-primary min-h-[44px] px-4 text-sm">
              Start a new session
            </Link>
            <Link href="/onboarding?path=store" className="btn-secondary min-h-[44px] px-4 text-sm">
              Standard store onboarding
            </Link>
          </div>
        </div>
      </div>
    );
  }

  const actionLogEntries = session.action_log ?? [];

  const actionLogContent = (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800 pb-3">
        <div className="flex items-center gap-2">
          <Terminal className="h-4 w-4 text-kas-400" aria-hidden />
          <h2 className="text-sm font-semibold text-zinc-100">Action Log</h2>
          <span
            data-testid="stream-mode-pill"
            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium ${
              streamMode === "live"
                ? "border-kas-700/60 bg-kas-900/40 text-kas-300"
                : "border-zinc-700 bg-zinc-900 text-zinc-300"
            }`}
          >
            <Radio className="h-3 w-3" aria-hidden />
            {streamMode === "live" ? "Live" : "Polling"}
          </span>
        </div>

        {session.rollback_available ? (
          <button
            type="button"
            data-testid="rollback-all-button"
            onClick={() => void runAction("rollback")}
            disabled={busyAction !== null}
            className="inline-flex min-h-[40px] items-center gap-1.5 rounded-lg border border-red-800/70 bg-red-950/50 px-3 py-1.5 text-xs font-medium text-red-200 transition hover:bg-red-900/50 disabled:opacity-50"
          >
            {busyAction === "rollback" ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
            ) : (
              <RotateCcw className="h-3.5 w-3.5" aria-hidden />
            )}
            Roll Back All
          </button>
        ) : null}
      </div>

      {actionLogEntries.length === 0 ? (
        <p className="rounded-lg border border-zinc-800/80 bg-zinc-950/60 p-4 text-xs text-zinc-400">
          No actions recorded yet. Every storefront read, configuration change, verification check, and rollback appears here in order.
        </p>
      ) : (
        <ol className="max-h-[460px] space-y-2 overflow-y-auto pr-1" aria-label="Session action log">
          {actionLogEntries.map((entry) => (
            <li
              key={`${entry.seq}-${entry.ts}`}
              className="rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-3 text-xs"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="font-mono text-[11px] text-zinc-500">#{entry.seq}</span>
                  <span className="font-medium text-zinc-200">{entry.action_type}</span>
                </div>
                <span className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${statusPillClasses(entry.status)}`}>
                  {entry.status}
                </span>
              </div>
              <p className="mt-1.5 text-zinc-300">{entry.summary}</p>
              <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-zinc-500">
                <span>Actor: {entry.actor}</span>
                <span>Target: {entry.target}</span>
                <span>{formatLocalTimestamp(entry.ts)}</span>
              </div>
              {entry.error_code ? (
                <p className="mt-1.5 font-mono text-[11px] text-red-400">Error code: {entry.error_code}</p>
              ) : null}
            </li>
          ))}
        </ol>
      )}
    </div>
  );

  return (
    <div className="mx-auto max-w-6xl px-4 py-8 sm:py-10">
      {/* Header */}
      <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="badge border-kas-700/60 bg-kas-900/50 text-xs text-kas-300">Guided Store Setup</span>
            <span className="badge border-zinc-700 bg-zinc-900 text-xs text-zinc-300">
              {formatPlatformLabel(session.platform)}
            </span>
            <span className="badge border-zinc-700 bg-zinc-900 text-xs text-zinc-300">
              {session.environment === "mainnet" ? "Mainnet" : "Testnet"}
            </span>
          </div>
          <h1 className="mt-2 text-2xl font-semibold text-zinc-50">Guided Store Setup</h1>
          <p className="mt-1 text-xs text-zinc-400">
            Optional walkthrough alongside standard self serve setup. Session{" "}
            <code className="font-mono text-zinc-300">{session.id}</code>
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Link href="/onboarding?path=store" className="btn-secondary min-h-[40px] px-3 text-xs">
            Self serve setup
          </Link>
          <Link href="/dashboard" className="btn-secondary min-h-[40px] px-3 text-xs">
            Dashboard
          </Link>
        </div>
      </div>

      {/* 2 Failure Hard Stop & Human Handoff Banner */}
      {halted ? (
        <section
          data-testid="human-handoff-banner"
          role="alert"
          className="mb-6 rounded-xl border border-amber-700/70 bg-amber-950/35 p-5"
        >
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-amber-300" aria-hidden />
            <div className="min-w-0 flex-1 space-y-3">
              <div>
                <h2 className="text-base font-semibold text-amber-100">
                  Setup paused after 2 consecutive failures
                </h2>
                <p className="mt-1 text-sm text-amber-200/90">
                  To protect your storefront configuration, mutating setup actions are disabled for this session. You can still roll back staged changes or request human setup help below.
                </p>
              </div>

              {session.handoff_reference_id ? (
                <div className="rounded-lg border border-amber-800/70 bg-zinc-950/70 p-4 text-sm text-zinc-200">
                  <p className="font-medium text-kas-300">Human setup help requested</p>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <span className="text-xs text-zinc-400">Reference ID:</span>
                    <code className="rounded bg-zinc-900 px-2 py-1 font-mono text-xs text-zinc-100">
                      {session.handoff_reference_id}
                    </code>
                    <CopyButton value={session.handoff_reference_id} label="Copy ID" />
                  </div>
                  <p className="mt-2 text-xs text-zinc-400">
                    Share this reference with{" "}
                    <a
                      href={`mailto:${GUIDED_SETUP_SUPPORT_EMAIL}?subject=Guided%20Store%20Setup%20Help%20(${encodeURIComponent(session.handoff_reference_id)})`}
                      className="text-kas-300 underline"
                    >
                      {GUIDED_SETUP_SUPPORT_EMAIL}
                    </a>{" "}
                    for direct troubleshooting.
                  </p>
                </div>
              ) : (
                <div className="flex flex-wrap items-center gap-3">
                  <button
                    type="button"
                    data-testid="request-human-handoff-button"
                    onClick={() => void runAction("handoff")}
                    disabled={busyAction !== null}
                    className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
                  >
                    {busyAction === "handoff" ? (
                      <>
                        <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                        Requesting help
                      </>
                    ) : (
                      <>
                        <HelpCircle className="h-4 w-4" aria-hidden />
                        Request Human Setup Help
                      </>
                    )}
                  </button>
                  <a
                    href={`mailto:${GUIDED_SETUP_SUPPORT_EMAIL}`}
                    className="text-xs text-amber-200 underline"
                  >
                    {GUIDED_SETUP_SUPPORT_EMAIL}
                  </a>
                </div>
              )}

              <div className="flex flex-wrap gap-3 pt-1 text-xs">
                <Link href="/docs/woocommerce" className="text-kas-300 underline">
                  WooCommerce manual guide
                </Link>
                <Link href="/docs/shopify" className="text-kas-300 underline">
                  Shopify manual guide
                </Link>
              </div>
            </div>
          </div>
        </section>
      ) : null}

      {/* Rollback & Partial Rollback Summary Banner */}
      {rollbackSummary.visible ? (
        <section
          data-testid="rollback-summary-banner"
          className={`mb-6 rounded-xl border p-5 ${
            rollbackSummary.isPartial
              ? "border-amber-700/70 bg-amber-950/30"
              : "border-kas-700/60 bg-kas-950/30"
          }`}
        >
          <div className="flex items-start gap-3">
            <RotateCcw className="mt-0.5 h-5 w-5 shrink-0 text-kas-300" aria-hidden />
            <div className="min-w-0 flex-1 space-y-3">
              <div>
                <h2 className="text-base font-semibold text-zinc-100">
                  {rollbackSummary.isPartial ? "Partial rollback completed" : "Staged changes rolled back"}
                </h2>
                <p className="mt-1 text-xs text-zinc-300">
                  {rollbackSummary.isPartial
                    ? "Some items were reverted automatically, while remaining items require manual cleanup on your store."
                    : "All staged configuration changes for this session have been reverted."}
                </p>
              </div>

              {rollbackSummary.reverted.length > 0 ? (
                <div>
                  <p className="text-xs font-medium text-kas-300">Reverted automatically</p>
                  <ul className="mt-1.5 space-y-1 text-xs text-zinc-300">
                    {rollbackSummary.reverted.map((item, idx) => (
                      <li key={`rev-${idx}`} className="rounded border border-zinc-800 bg-zinc-950/60 px-3 py-1.5">
                        <span className="font-medium text-zinc-100">{item.target}</span>
                        {item.detail ? <span className="ml-2 text-zinc-400">{item.detail}</span> : null}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}

              {rollbackSummary.failed.length > 0 ? (
                <div>
                  <p className="text-xs font-medium text-red-300">Could not revert automatically</p>
                  <ul className="mt-1.5 space-y-1 text-xs text-red-200">
                    {rollbackSummary.failed.map((item, idx) => (
                      <li key={`fail-${idx}`} className="rounded border border-red-900/60 bg-red-950/40 px-3 py-1.5">
                        <span className="font-medium">{item.target}</span>
                        {item.detail ? <span className="ml-2 text-red-300/90">{item.detail}</span> : null}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}

              {rollbackSummary.manualCleanupSteps.length > 0 ? (
                <div>
                  <p className="text-xs font-medium text-amber-200">Manual cleanup steps</p>
                  <ol className="mt-1.5 space-y-2 text-xs text-zinc-200">
                    {rollbackSummary.manualCleanupSteps.map((step, idx) => (
                      <li
                        key={`cleanup-${idx}`}
                        className="flex flex-col gap-2 rounded-lg border border-amber-800/60 bg-zinc-950/70 p-3 sm:flex-row sm:items-center sm:justify-between"
                      >
                        <div className="min-w-0">
                          <p className="font-medium text-amber-100">{step.target}</p>
                          <p className="mt-0.5 text-zinc-300">{step.instruction}</p>
                        </div>
                        <CopyButton value={`${step.target}: ${step.instruction}`} label="Copy step" />
                      </li>
                    ))}
                  </ol>
                </div>
              ) : null}
            </div>
          </div>
        </section>
      ) : null}

      {/* Pending approval reminder when user minimized the modal */}
      {pendingApproval && !approvalModalOpen ? (
        <div className="mb-6 flex flex-col gap-3 rounded-xl border border-kas-500/50 bg-kas-950/35 p-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <p className="text-sm font-medium text-kas-200">Configuration change waiting for your approval</p>
            <p className="mt-0.5 text-xs text-zinc-300">
              Review the exact before and after diff for <code className="font-mono">{pendingApproval.step_key}</code> before applying it.
            </p>
          </div>
          <button
            type="button"
            onClick={() => setDismissedApprovalToken(null)}
            className="btn-primary min-h-[44px] shrink-0 px-4 text-xs sm:text-sm"
          >
            Review Pending Diff
          </button>
        </div>
      ) : null}

      {error ? (
        <div className="mb-6">
          <ErrorBanner message={error} />
        </div>
      ) : null}

      {/* Desktop Split Pane */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        {/* Left Pane: 5 Step Wizard */}
        <div className="min-w-0 space-y-6 lg:col-span-7">
          {/* 5 Step Stepper */}
          <ol className="grid grid-cols-1 gap-2 sm:grid-cols-5" aria-label="Setup progress">
            {GUIDED_ONBOARDING_STEPS.map((stepItem) => {
              const completed =
                stepItem.number < currentStep ||
                (stepItem.number === 5 && session.state === "promoted_mainnet");
              const active = stepItem.number === currentStep && session.state !== "promoted_mainnet";
              return (
                <li
                  key={stepItem.number}
                  aria-current={active ? "step" : undefined}
                  className={`rounded-lg border px-3 py-2.5 text-xs transition ${
                    active
                      ? "border-kas-500 bg-kas-500/10 text-kas-200"
                      : completed
                        ? "border-kas-800/70 bg-kas-950/30 text-zinc-200"
                        : "border-zinc-800 bg-zinc-950/50 text-zinc-500"
                  }`}
                >
                  <div className="flex items-center gap-1.5 font-mono text-[11px]">
                    {completed ? (
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-kas-400" aria-hidden />
                    ) : (
                      <span>{stepItem.number}.</span>
                    )}
                    <span className="truncate font-sans font-medium">{stepItem.shortTitle}</span>
                  </div>
                </li>
              );
            })}
          </ol>

          {/* Step 1: Store URL & Recon */}
          <section className="card space-y-4 p-5" aria-labelledby="step-1-heading">
            <div className="flex items-center justify-between gap-2">
              <h2 id="step-1-heading" className="text-base font-semibold text-zinc-100">
                1. Store URL &amp; Recon
              </h2>
              {currentStep > 1 ? (
                <span className="badge border-kas-700/60 bg-kas-900/40 text-xs text-kas-300">Complete</span>
              ) : null}
            </div>
            <p className="text-xs text-zinc-400">
              Enter your storefront URL so KasGate can inspect your public storefront metadata and detect whether you run WooCommerce or Shopify.
            </p>
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="sm:col-span-2">
                <label htmlFor="guided-store-url" className="label">
                  Store URL
                </label>
                <input
                  id="guided-store-url"
                  type="url"
                  placeholder="https://yourstore.com"
                  value={storeUrl}
                  onChange={(e) => setStoreUrl(e.target.value)}
                  disabled={!canMutate || busyAction !== null}
                  className="input w-full"
                />
              </div>
              <div>
                <label htmlFor="guided-platform-select" className="label">
                  Platform
                </label>
                <select
                  id="guided-platform-select"
                  value={platformChoice}
                  onChange={(e) => setPlatformChoice(e.target.value as "auto" | "woocommerce" | "shopify")}
                  disabled={!canMutate || busyAction !== null}
                  className="input w-full"
                >
                  <option value="auto">Auto detect</option>
                  <option value="woocommerce">WooCommerce</option>
                  <option value="shopify">Shopify</option>
                </select>
              </div>
            </div>
            {session.store_url ? (
              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 px-3 py-2 text-xs text-zinc-300">
                Detected store: <span className="font-mono text-zinc-100">{session.store_url}</span>{" "}
                ({formatPlatformLabel(session.platform)})
              </div>
            ) : null}
            <button
              type="button"
              data-testid="step-recon-button"
              onClick={() =>
                void runAction("recon", {
                  store_url: storeUrl.trim(),
                  ...(platformChoice !== "auto" ? { platform: platformChoice } : {}),
                })
              }
              disabled={!canMutate || busyAction !== null || !storeUrl.trim()}
              className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
            >
              {busyAction === "recon" ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                  Running storefront recon
                </>
              ) : (
                <>
                  Run Storefront Recon
                  <ArrowRight className="h-4 w-4" aria-hidden />
                </>
              )}
            </button>
          </section>

          {/* Step 2: Verify Ownership */}
          <section className="card space-y-4 p-5" aria-labelledby="step-2-heading">
            <div className="flex items-center justify-between gap-2">
              <h2 id="step-2-heading" className="text-base font-semibold text-zinc-100">
                2. Verify Ownership
              </h2>
              {session.ownership_verified ? (
                <span className="badge border-kas-700/60 bg-kas-900/40 text-xs text-kas-300">Verified</span>
              ) : null}
            </div>

            <div className="rounded-lg border border-kas-800/50 bg-kas-950/25 p-3 text-xs text-zinc-300">
              <div className="flex items-start gap-2">
                <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-kas-400" aria-hidden />
                <span>
                  Non custodial and least privilege: KasGate never asks for wallet seeds or private keys.
                </span>
              </div>
            </div>

            {activePlatform === "woocommerce" || session.state === "awaiting_plugin_install" ? (
              <div className="space-y-3 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-sm font-medium text-zinc-100">WooCommerce Plugin Pairing</p>
                  {session.state === "awaiting_plugin_install" ? (
                    <span className="badge border-amber-700/70 bg-amber-950/50 text-xs text-amber-200">
                      Plugin install required
                    </span>
                  ) : null}
                </div>
                <p className="text-xs text-zinc-400">
                  Install the KasGate Pay WordPress plugin on your WooCommerce store, then paste the 15 minute Plugin Pairing Code in your plugin settings.
                </p>
                <div className="flex flex-wrap items-center gap-3">
                  <a
                    href={WOOCOMMERCE_PAIRING_PLUGIN_URL}
                    data-testid="woo-plugin-download-link"
                    className="btn-secondary min-h-[44px] border-kas-500/50 px-4 text-xs text-kas-200"
                  >
                    <Download className="h-4 w-4" aria-hidden />
                    Download WooCommerce Plugin ZIP
                  </a>
                </div>
                {session.pairing_code ? (
                  <div className="rounded-lg border border-kas-800/60 bg-zinc-900/70 p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <p className="text-[11px] uppercase tracking-wider text-zinc-400">15 minute Plugin Pairing Code</p>
                        <p className="mt-1 font-mono text-base font-semibold tracking-wider text-kas-300">
                          {session.pairing_code}
                        </p>
                        {pairingCountdown ? (
                          <p className="mt-0.5 text-[11px] text-zinc-400">{pairingCountdown}</p>
                        ) : null}
                      </div>
                      <CopyButton value={session.pairing_code} label="Copy code" />
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}

            {activePlatform === "shopify" ? (
              <div className="space-y-3 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
                <p className="text-sm font-medium text-zinc-100">Shopify Connection Mode</p>
                <div className="grid gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Shopify setup mode">
                  <button
                    type="button"
                    role="radio"
                    aria-checked={shopifyMode === "mode_b"}
                    onClick={() => setShopifyMode("mode_b")}
                    disabled={!canMutate || busyAction !== null}
                    className={`rounded-lg border p-3 text-left text-xs transition ${
                      shopifyMode === "mode_b"
                        ? "border-kas-500 bg-kas-500/10 text-zinc-100"
                        : "border-zinc-800 bg-zinc-900/60 text-zinc-300 hover:border-zinc-700"
                    }`}
                  >
                    <p className="font-medium">Mode B: Pay Link (Default)</p>
                    <p className="mt-1 text-zinc-400">
                      Fastest setup using embeddable Pay buttons and hosted Checkout Links with no Partner approval.
                    </p>
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={shopifyMode === "mode_a"}
                    onClick={() => setShopifyMode("mode_a")}
                    disabled={!canMutate || busyAction !== null}
                    className={`rounded-lg border p-3 text-left text-xs transition ${
                      shopifyMode === "mode_a"
                        ? "border-kas-500 bg-kas-500/10 text-zinc-100"
                        : "border-zinc-800 bg-zinc-900/60 text-zinc-300 hover:border-zinc-700"
                    }`}
                  >
                    <p className="font-medium">Mode A: Partner Dev Bridge (Opt in)</p>
                    <p className="mt-1 text-zinc-400">
                      Connect a custom Shopify Payments Partner bridge for native checkout integration.
                    </p>
                  </button>
                </div>
              </div>
            ) : null}

            <button
              type="button"
              data-testid="step-verify-ownership-button"
              onClick={() =>
                void runAction("verify-ownership", {
                  ...(activePlatform ? { platform: activePlatform } : {}),
                  ...(activePlatform === "shopify" ? { shopify_mode: shopifyMode } : {}),
                })
              }
              disabled={!canMutate || busyAction !== null}
              className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
            >
              {busyAction === "verify-ownership" ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                  Verifying ownership
                </>
              ) : (
                <>
                  Verify Ownership
                  <ArrowRight className="h-4 w-4" aria-hidden />
                </>
              )}
            </button>
          </section>

          {/* Step 3: Stage Testnet Config */}
          <section className="card space-y-4 p-5" aria-labelledby="step-3-heading">
            <div className="flex items-center justify-between gap-2">
              <h2 id="step-3-heading" className="text-base font-semibold text-zinc-100">
                3. Stage Testnet Config
              </h2>
              {currentStep > 3 ? (
                <span className="badge border-kas-700/60 bg-kas-900/40 text-xs text-kas-300">Staged</span>
              ) : null}
            </div>
            <p className="text-xs text-zinc-400">
              All configuration writes stay scoped to Testnet 10 until a Testnet payment passes. Every write displays a before and after diff for your explicit approval.
            </p>
            <div className="flex flex-wrap gap-3">
              {pendingApproval ? (
                <button
                  type="button"
                  data-testid="open-approval-modal-button"
                  onClick={() => setDismissedApprovalToken(null)}
                  disabled={!canMutate || busyAction !== null}
                  className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
                >
                  Review &amp; Approve Diff
                </button>
              ) : (
                <button
                  type="button"
                  data-testid="step-stage-testnet-button"
                  onClick={() => void runAction("apply", { stage_only: true })}
                  disabled={!canMutate || busyAction !== null || !session.ownership_verified}
                  className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
                >
                  {busyAction === "apply" ? (
                    <>
                      <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                      Preparing Testnet config
                    </>
                  ) : (
                    <>
                      Stage Testnet Config
                      <ArrowRight className="h-4 w-4" aria-hidden />
                    </>
                  )}
                </button>
              )}
            </div>
          </section>

          {/* Step 4: Testnet Payment Check */}
          <section className="card space-y-4 p-5" aria-labelledby="step-4-heading">
            <div className="flex items-center justify-between gap-2">
              <h2 id="step-4-heading" className="text-base font-semibold text-zinc-100">
                4. Testnet Payment Check
              </h2>
              {session.testnet_tx_id ? (
                <span className="badge border-kas-700/60 bg-kas-900/40 text-xs text-kas-300">Verified</span>
              ) : null}
            </div>
            <p className="text-xs text-zinc-400">
              Confirm a Testnet 10 checkout transaction before Mainnet promotion unlocks.
            </p>
            <div>
              <label htmlFor="guided-testnet-tx" className="label">
                Testnet transaction ID (optional if auto detected)
              </label>
              <input
                id="guided-testnet-tx"
                type="text"
                placeholder="Paste Testnet 10 tx id if prompted"
                value={testnetTxInput}
                onChange={(e) => setTestnetTxInput(e.target.value)}
                disabled={!canMutate || busyAction !== null}
                className="input w-full font-mono text-xs"
              />
            </div>
            {session.testnet_tx_id ? (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-kas-800/60 bg-kas-950/30 p-3 text-xs">
                <div className="min-w-0">
                  <p className="text-kas-300">Verified Testnet transaction</p>
                  <p className="mt-0.5 truncate font-mono text-zinc-200">{session.testnet_tx_id}</p>
                </div>
                <CopyButton value={session.testnet_tx_id} label="Copy TX" />
              </div>
            ) : null}
            <button
              type="button"
              data-testid="step-verify-testnet-button"
              onClick={() =>
                void runAction(
                  "verify-testnet",
                  testnetTxInput.trim() ? { testnet_tx_id: testnetTxInput.trim() } : {},
                )
              }
              disabled={!canMutate || busyAction !== null}
              className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
            >
              {busyAction === "verify-testnet" ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                  Checking Testnet payment
                </>
              ) : (
                <>
                  Verify Testnet Payment
                  <ArrowRight className="h-4 w-4" aria-hidden />
                </>
              )}
            </button>
          </section>

          {/* Step 5: Go Live (Mainnet) */}
          <section className="card space-y-4 p-5" aria-labelledby="step-5-heading">
            <div className="flex items-center justify-between gap-2">
              <h2 id="step-5-heading" className="text-base font-semibold text-zinc-100">
                5. Go Live (Mainnet)
              </h2>
              {session.state === "promoted_mainnet" ? (
                <span className="badge border-kas-700/60 bg-kas-900/40 text-xs text-kas-300">Live on Mainnet</span>
              ) : null}
            </div>
            <p className="text-xs text-zinc-400">
              Mainnet promotion stays locked until Step 4 confirms a verified Testnet payment.
            </p>
            {session.state === "promoted_mainnet" ? (
              <div className="rounded-lg border border-kas-700/60 bg-kas-950/35 p-4 text-sm text-kas-200">
                <p className="font-medium">Your store is live on Mainnet.</p>
                <div className="mt-3 flex flex-wrap gap-3">
                  <Link href="/dashboard" className="btn-primary min-h-[44px] px-4 text-xs">
                    Open Dashboard
                    <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                  </Link>
                </div>
              </div>
            ) : (
              <button
                type="button"
                data-testid="step-promote-mainnet-button"
                onClick={() => void runAction("promote")}
                disabled={!canPromote || busyAction !== null}
                className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm disabled:opacity-50"
              >
                {busyAction === "promote" ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                    Promoting to Mainnet
                  </>
                ) : (
                  <>
                    <Store className="h-4 w-4" aria-hidden />
                    Go Live (Mainnet)
                  </>
                )}
              </button>
            )}
          </section>
        </div>

        {/* Right Pane (Desktop) */}
        <aside className="hidden lg:col-span-5 lg:block">
          <div className="card sticky top-6 p-5">{actionLogContent}</div>
        </aside>
      </div>

      {/* Collapsible Bottom Drawer (Mobile) */}
      <div className="mt-6 lg:hidden">
        <div className="card overflow-hidden">
          <button
            type="button"
            onClick={() => setMobileLogOpen((open) => !open)}
            className="flex min-h-[48px] w-full items-center justify-between px-4 py-3 text-left text-sm font-medium text-zinc-100"
            aria-expanded={mobileLogOpen}
          >
            <span className="flex items-center gap-2">
              <Terminal className="h-4 w-4 text-kas-400" aria-hidden />
              Action Log ({actionLogEntries.length})
              <span className="rounded-full border border-zinc-700 bg-zinc-900 px-2 py-0.5 text-[11px] text-zinc-300">
                {streamMode === "live" ? "Live" : "Polling"}
              </span>
            </span>
            {mobileLogOpen ? (
              <ChevronDown className="h-4 w-4 text-zinc-400" aria-hidden />
            ) : (
              <ChevronUp className="h-4 w-4 text-zinc-400" aria-hidden />
            )}
          </button>
          {mobileLogOpen ? <div className="border-t border-zinc-800 p-4">{actionLogContent}</div> : null}
        </div>
      </div>

      {/* Explicit Diff Approval Modal */}
      {approvalModalOpen && pendingApproval ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="approval-modal-title"
          data-testid="diff-approval-modal"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
        >
          <div className="card max-h-[90vh] w-full max-w-3xl overflow-y-auto border-kas-500/50 p-5 sm:p-6">
            <div className="flex items-start justify-between gap-3">
              <div>
                <span className="badge border-kas-700/60 bg-kas-900/50 text-xs text-kas-300">
                  Explicit confirmation required
                </span>
                <h2 id="approval-modal-title" className="mt-2 text-lg font-semibold text-zinc-50">
                  Review configuration diff before applying
                </h2>
                <p className="mt-1 text-xs text-zinc-400">
                  Step <code className="font-mono text-zinc-200">{pendingApproval.step_key}</code>{" "}
                  expires {formatLocalTimestamp(pendingApproval.expires_at)}. Nothing writes to your store until you click Approve &amp; Apply.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setDismissedApprovalToken(pendingApproval.approval_token)}
                className="rounded-lg p-2 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-100"
                aria-label="Close diff preview"
              >
                <X className="h-4 w-4" aria-hidden />
              </button>
            </div>

            <div className="mt-4 grid gap-4 md:grid-cols-2">
              <div className="min-w-0">
                <p className="mb-1.5 text-xs font-medium text-zinc-400">Before</p>
                <pre className="max-h-64 overflow-auto rounded-lg border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs text-zinc-300">
                  <code>{formatDiffValue(pendingApproval.diff_before)}</code>
                </pre>
              </div>
              <div className="min-w-0">
                <p className="mb-1.5 text-xs font-medium text-kas-300">After</p>
                <pre className="max-h-64 overflow-auto rounded-lg border border-kas-800/70 bg-zinc-950 p-3 font-mono text-xs text-kas-200">
                  <code>{formatDiffValue(pendingApproval.diff_after)}</code>
                </pre>
              </div>
            </div>

            <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-zinc-800 pt-4">
              <p className="font-mono text-[11px] text-zinc-500">
                Payload hash: {pendingApproval.payload_hash.slice(0, 16)}
              </p>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => setDismissedApprovalToken(pendingApproval.approval_token)}
                  className="btn-secondary min-h-[44px] px-4 text-xs"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  data-testid="approve-and-apply-button"
                  onClick={() => void handleApprovePendingDiff()}
                  disabled={!canMutate || busyAction !== null}
                  className="btn-primary min-h-[44px] px-4 text-xs sm:text-sm"
                >
                  {busyAction === "apply" ? (
                    <>
                      <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                      Applying change
                    </>
                  ) : (
                    "Approve & Apply"
                  )}
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
