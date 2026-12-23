"use client";

import { AlertTriangle, ArrowRight } from "lucide-react";
import Link from "next/link";
import type { Payout409Info } from "@/lib/walletless";

export function PayoutRequiredBanner({
  info,
  onJumpToPayout,
}: {
  info: Payout409Info | null;
  /** Optional in-dashboard jump handler (switches to Store tab and scrolls to #dash-payout). */
  onJumpToPayout?: () => void;
}) {
  if (!info) return null;

  return (
    <div
      role="alert"
      data-testid="payout-required-banner"
      data-error-kind={info.kind}
      className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 text-sm text-amber-100"
    >
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <AlertTriangle className="mt-0.5 h-4 w-4 flex-none text-amber-300" aria-hidden />
        <div className="min-w-0">
          <p className="font-medium text-amber-100">{info.title}</p>
          <p className="mt-0.5 text-xs text-amber-200/85">{info.message}</p>
        </div>
      </div>
      {onJumpToPayout ? (
        <button type="button" className="btn-primary whitespace-nowrap text-xs" onClick={onJumpToPayout}>
          {info.ctaLabel}
          <ArrowRight className="h-3.5 w-3.5" aria-hidden />
        </button>
      ) : (
        <Link href="/dashboard#dash-payout" className="btn-primary whitespace-nowrap text-xs">
          {info.ctaLabel}
          <ArrowRight className="h-3.5 w-3.5" aria-hidden />
        </Link>
      )}
    </div>
  );
}
