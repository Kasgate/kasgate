"use client";

import { ArrowRight, Loader2, ShieldCheck, Sparkles } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { normalizeOnboardingConfig, type GuidedOnboardingSession } from "@/lib/guided-onboarding";

export function GuidedStoreSetupCta({
  platform,
  className = "",
  compact = false,
}: {
  platform?: "shopify" | "woocommerce";
  className?: string;
  compact?: boolean;
}) {
  const router = useRouter();
  const [enabled, setEnabled] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetch("/api/onboarding/config", { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : { enabled: false }))
      .then((raw) => {
        if (!cancelled) {
          setEnabled(normalizeOnboardingConfig(raw).enabled);
        }
      })
      .catch(() => {
        if (!cancelled) setEnabled(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!enabled) return null;

  async function handleStart() {
    setStarting(true);
    setError(null);
    try {
      const payload = platform ? { platform } : {};
      const session = await apiFetch<GuidedOnboardingSession>("/api/onboarding/sessions", {
        method: "POST",
        body: payload,
      });
      router.push(`/onboarding/assistant/${encodeURIComponent(session.id)}`);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        const nextUrl = platform
          ? `/onboarding?path=store&next=guided&platform=${encodeURIComponent(platform)}`
          : "/onboarding?path=store&next=guided";
        router.push(nextUrl);
        return;
      }
      setError(errorMessage(err));
      setStarting(false);
    }
  }

  return (
    <section
      data-testid="guided-store-setup-cta"
      className={`card border-kas-500/35 bg-[linear-gradient(135deg,rgba(16,185,129,0.10),rgba(9,9,11,0.92)_65%)] ${compact ? "p-4" : "p-5"} ${className}`}
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="badge border-kas-700/60 bg-kas-900/50 text-xs text-kas-300">
              <Sparkles className="h-3.5 w-3.5" aria-hidden />
              Optional helper
            </span>
            <span className="inline-flex items-center gap-1 text-xs text-zinc-400">
              <ShieldCheck className="h-3.5 w-3.5 text-kas-400" aria-hidden />
              Testnet first with one tap rollback
            </span>
          </div>
          <p className="mt-2 text-sm font-medium text-zinc-100">
            {platform === "shopify"
              ? "Want a guided walkthrough for Shopify? Try Guided Store Setup"
              : platform === "woocommerce"
                ? "Want a guided walkthrough for WooCommerce? Try Guided Store Setup"
                : "Want a guided walkthrough? Try Guided Store Setup"}
          </p>
          <p className="mt-1 text-xs text-zinc-400">
            Available alongside standard self serve setup. Review every change before it applies and confirm a Testnet payment before going live.
          </p>
          {error ? (
            <p className="mt-2 text-xs text-red-400" role="alert">
              {error}
            </p>
          ) : null}
        </div>
        <button
          type="button"
          onClick={handleStart}
          disabled={starting}
          className="btn-secondary min-h-[44px] shrink-0 border-kas-500/50 px-4 text-xs text-kas-200 hover:bg-kas-500/10 sm:text-sm"
        >
          {starting ? (
            <>
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
              Starting setup
            </>
          ) : (
            <>
              Guided Store Setup
              <ArrowRight className="h-4 w-4" aria-hidden />
            </>
          )}
        </button>
      </div>
    </section>
  );
}
