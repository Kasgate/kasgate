"use client";

import { ArrowRight, ShieldCheck, Sparkles } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import { normalizeOnboardingConfig, type GuidedOnboardingPlatform } from "@/lib/guided-onboarding";

export function GuidedStoreSetupCta({
  platform,
  className = "",
  compact = false,
}: {
  platform?: GuidedOnboardingPlatform;
  className?: string;
  compact?: boolean;
}) {
  const [enabled, setEnabled] = useState(false);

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

  const targetHref = platform
    ? `/onboarding/assistant?platform=${encodeURIComponent(platform)}`
    : "/onboarding/assistant";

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
        </div>
        <Link
          href={targetHref}
          className="btn-secondary min-h-[44px] shrink-0 border-kas-500/50 px-4 text-xs text-kas-200 hover:bg-kas-500/10 sm:text-sm"
        >
          Guided Store Setup
          <ArrowRight className="h-4 w-4" aria-hidden />
        </Link>
      </div>
    </section>
  );
}
