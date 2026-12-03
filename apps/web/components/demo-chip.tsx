import { DEMO_TOOLTIP, isDemoEndpoint } from "@/lib/demo-endpoints";

/** Neutral "Demo" chip for endpoints KasGate runs itself. Renders nothing for any other endpoint. */
export function DemoChip({ slug, payTo }: { slug: string; payTo: string }) {
  if (!isDemoEndpoint({ slug, pay_to: payTo })) return null;
  return (
    <span className="group relative inline-flex">
      <span tabIndex={0} className="badge border-zinc-700 bg-zinc-900 text-zinc-300 outline-none focus-visible:ring-1 focus-visible:ring-kas-400" aria-label={`Demo. ${DEMO_TOOLTIP}`}>
        Demo
      </span>
      <span role="tooltip" className="pointer-events-none absolute bottom-full left-0 z-20 mb-2 hidden w-64 rounded-md border border-zinc-800 bg-zinc-950 p-3 text-xs text-zinc-300 shadow-xl group-focus-within:block group-hover:block">
        {DEMO_TOOLTIP}
      </span>
    </span>
  );
}
