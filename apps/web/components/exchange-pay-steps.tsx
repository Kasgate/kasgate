"use client";

import { Landmark } from "lucide-react";
import type { ReactNode } from "react";
import { EXCHANGE_PAY_COPY } from "@/lib/exchange-pay-copy";

export function ExchangePaySteps({ children, className = "" }: { children: ReactNode; className?: string }) {
  return (
    <div
      className={"w-full min-w-0 space-y-3 rounded-lg border border-emerald-500/40 bg-zinc-950 p-3 text-left text-zinc-200 " + className}
      data-testid="exchange-pay-steps"
    >
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <p className="inline-flex items-center gap-1.5 text-sm font-semibold text-emerald-300">
          <Landmark className="h-4 w-4 shrink-0" aria-hidden />
          {EXCHANGE_PAY_COPY.label}
        </p>
        {children}
      </div>
      <ol className="list-decimal space-y-1 break-words pl-5 text-xs leading-relaxed text-zinc-200">
        {EXCHANGE_PAY_COPY.steps.map((step) => (
          <li key={step}>{step}</li>
        ))}
      </ol>
    </div>
  );
}
