import { ShieldCheck } from "lucide-react";
import { readReputation, reputationDetails, scoreTone } from "@/lib/reputation";
import type { Reputation } from "@/lib/types";

/** Seller reputation score (kasgate-reputation-v1). Renders nothing when the gateway sends no reputation. */
export function ReputationChip({ reputation }: { reputation?: Reputation | null }) {
  const view = readReputation(reputation);
  if (!view) return null;
  const details = reputationDetails(view);
  const label = view.score === null ? "New" : String(view.score);
  const summary = view.score === null ? "Reputation: new seller" : `Reputation score ${view.score} out of 100`;

  return (
    <span className="group relative inline-flex">
      <span tabIndex={0} className={`badge gap-1 font-mono outline-none focus-visible:ring-1 focus-visible:ring-kas-400 ${scoreTone(view.score)}`} aria-label={[summary, ...details].join(". ")}>
        <ShieldCheck className="h-3 w-3" aria-hidden />
        {label}
      </span>
      <span role="tooltip" className="pointer-events-none absolute bottom-full left-0 z-20 mb-2 hidden w-64 rounded-md border border-zinc-800 bg-zinc-950 p-3 text-xs text-zinc-300 shadow-xl group-focus-within:block group-hover:block">
        <span className="mb-1 block font-medium text-zinc-100">{summary}</span>
        {details.map((line) => (
          <span key={line} className="block text-zinc-400">
            {line}
          </span>
        ))}
      </span>
    </span>
  );
}
