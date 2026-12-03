import { NODE_HEALTH_LABEL, nodeHealthDetails, readNodeHealth, type NodeHealthState } from "@/lib/node-health";
import type { NodeHealth } from "@/lib/types";

const TONE: Record<NodeHealthState, { badge: string; dot: string }> = {
  synced: { badge: "border-emerald-800 bg-emerald-500/10 text-emerald-300", dot: "bg-emerald-400" },
  syncing: { badge: "border-amber-800 bg-amber-500/10 text-amber-300", dot: "bg-amber-400" },
  down: { badge: "border-red-900 bg-red-500/10 text-red-300", dot: "bg-red-400" },
};

/** Kaspa node health (kasrelay-v1 node_health). Renders nothing until the gateway has a result. */
export function NodeHealthBadge({ health }: { health?: NodeHealth | null }) {
  const view = readNodeHealth(health);
  if (!view) return null;
  const label = NODE_HEALTH_LABEL[view.state];
  const details = nodeHealthDetails(view);
  const tone = TONE[view.state];

  return (
    <span className="group relative inline-flex">
      <span tabIndex={0} className={`badge gap-1.5 outline-none focus-visible:ring-1 focus-visible:ring-kas-400 ${tone.badge}`} aria-label={[`Node ${label}`, ...details].join(". ")}>
        <span className={`h-1.5 w-1.5 rounded-full ${tone.dot}`} aria-hidden />
        {label}
      </span>
      <span role="tooltip" className="pointer-events-none absolute bottom-full left-0 z-20 mb-2 hidden w-64 rounded-md border border-zinc-800 bg-zinc-950 p-3 text-xs text-zinc-300 shadow-xl group-focus-within:block group-hover:block">
        <span className="mb-1 block font-medium text-zinc-100">Node {label.toLowerCase()}</span>
        {details.map((line) => (
          <span key={line} className="block text-zinc-400">
            {line}
          </span>
        ))}
      </span>
    </span>
  );
}
