"use client";

import { ArrowRight, CheckCircle2, Circle, Code2, Store, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  computeGuidedOnboarding,
  guidedOnboardingStorageKey,
  resolveStoredOnboardingPrefs,
  serializeStoredOnboardingPrefs,
  type OnboardingPath,
} from "@/lib/onboarding-checklist";

export function DashboardOnboardingChecklist({
  merchantId,
  payoutConfigured,
  kaspaAddress,
  settlementAddress,
  payLinksCount,
  endpointsCount,
  onJumpToSection,
}: {
  merchantId?: string | null;
  payoutConfigured: boolean;
  kaspaAddress?: string | null;
  settlementAddress?: string | null;
  payLinksCount: number;
  endpointsCount: number;
  onJumpToSection: (hash: string) => void;
}) {
  const storageKey = useMemo(() => guidedOnboardingStorageKey(merchantId), [merchantId]);
  const [hydrated, setHydrated] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [chosenPath, setChosenPath] = useState<OnboardingPath | null>(null);

  useEffect(() => {
    try {
      const genericKey = guidedOnboardingStorageKey(null);
      const prefs = resolveStoredOnboardingPrefs(
        window.localStorage.getItem(storageKey),
        genericKey !== storageKey ? window.localStorage.getItem(genericKey) : null,
      );
      setDismissed(prefs.dismissed);
      setChosenPath(prefs.chosenPath);
    } catch {
      /* ignore storage errors */
    } finally {
      setHydrated(true);
    }
  }, [storageKey]);

  function persist(next: { dismissed: boolean; chosenPath: OnboardingPath | null }) {
    try {
      window.localStorage.setItem(storageKey, serializeStoredOnboardingPrefs(next));
    } catch {
      /* ignore storage errors */
    }
  }

  function selectPath(path: OnboardingPath) {
    setChosenPath(path);
    persist({ dismissed, chosenPath: path });
  }

  function handleDismiss() {
    setDismissed(true);
    persist({ dismissed: true, chosenPath });
  }

  const state = useMemo(
    () =>
      computeGuidedOnboarding({
        chosenPath,
        payoutConfigured,
        kaspaAddress,
        settlementAddress,
        payLinksCount,
        endpointsCount,
        dismissed,
      }),
    [chosenPath, payoutConfigured, kaspaAddress, settlementAddress, payLinksCount, endpointsCount, dismissed],
  );

  if (!hydrated || !state.visible) return null;

  return (
    <section
      id="dash-onboarding"
      aria-labelledby="onboarding-checklist-heading"
      data-testid="dashboard-onboarding-checklist"
      className="card min-w-0 border-[#72b9a8]/40 bg-[linear-gradient(135deg,rgba(114,185,168,0.08),transparent_55%)] p-4 sm:p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 id="onboarding-checklist-heading" className="text-base font-semibold text-zinc-100">
              Two minute setup checklist
            </h2>
            <span
              className="badge border-kas-800 bg-kas-900/30 font-mono text-xs text-kas-300"
              data-testid="onboarding-progress"
            >
              {state.completedCount}/{state.totalCount} complete
            </span>
          </div>
          <p className="mt-1 text-xs text-zinc-400">
            Finish these three quick steps to start accepting payments or serving pay per call APIs.
          </p>
        </div>
        <button
          type="button"
          className="btn-ghost min-h-[36px] px-2.5 text-xs text-zinc-400 hover:text-zinc-200"
          onClick={handleDismiss}
          data-testid="onboarding-dismiss"
        >
          <X className="h-3.5 w-3.5" aria-hidden />
          Dismiss
        </button>
      </div>

      <ol className="mt-4 grid min-w-0 gap-3 md:grid-cols-3">
        {state.steps.map((step) => (
          <li
            key={step.id}
            data-onboarding-step={step.id}
            data-onboarding-done={step.done ? "true" : "false"}
            className={
              "flex min-w-0 flex-col justify-between gap-3 rounded-xl border p-3.5 transition " +
              (step.done
                ? "border-emerald-700/60 bg-emerald-950/20"
                : "border-zinc-800 bg-zinc-950/70")
            }
          >
            <div className="flex min-w-0 items-start gap-2.5">
              {step.done ? (
                <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" aria-hidden />
              ) : (
                <Circle className="mt-0.5 h-4 w-4 shrink-0 text-zinc-600" aria-hidden />
              )}
              <div className="min-w-0">
                <p className="text-sm font-medium text-zinc-100">
                  {step.stepNumber}. {step.title}
                </p>
                <p className="mt-1 text-xs leading-relaxed text-zinc-400">{step.description}</p>
              </div>
            </div>

            {step.id === "choose-path" ? (
              <div className="flex flex-wrap gap-2" role="group" aria-label="Choose your primary path">
                <button
                  type="button"
                  aria-pressed={chosenPath === "store"}
                  data-testid="onboarding-path-store"
                  onClick={() => selectPath("store")}
                  className={
                    "inline-flex min-h-[38px] flex-1 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border px-2.5 py-1.5 text-xs font-medium transition " +
                    (chosenPath === "store"
                      ? "border-emerald-500/70 bg-emerald-500/15 text-emerald-200"
                      : "border-zinc-700 bg-zinc-900 text-zinc-300 hover:border-zinc-500")
                  }
                >
                  <Store className="h-3.5 w-3.5 shrink-0" aria-hidden />
                  <span>Store / Checkout</span>
                </button>
                <button
                  type="button"
                  aria-pressed={chosenPath === "api"}
                  data-testid="onboarding-path-api"
                  onClick={() => selectPath("api")}
                  className={
                    "inline-flex min-h-[38px] flex-1 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border px-2.5 py-1.5 text-xs font-medium transition " +
                    (chosenPath === "api"
                      ? "border-emerald-500/70 bg-emerald-500/15 text-emerald-200"
                      : "border-zinc-700 bg-zinc-900 text-zinc-300 hover:border-zinc-500")
                  }
                >
                  <Code2 className="h-3.5 w-3.5 shrink-0" aria-hidden />
                  <span>API / Agent</span>
                </button>
              </div>
            ) : (
              <button
                type="button"
                data-testid={"onboarding-action-" + step.id}
                onClick={() => onJumpToSection(step.targetHash)}
                className="btn-secondary min-h-[38px] w-full justify-center px-3 py-1.5 text-xs"
              >
                {step.actionLabel}
                <ArrowRight className="h-3.5 w-3.5" aria-hidden />
              </button>
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
