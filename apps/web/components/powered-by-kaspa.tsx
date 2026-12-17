import { KaspaCoinMark } from "@/components/kaspa-coin-mark";

/** "Powered by Kaspa" badge: the official Kaspa coin brand mark (kaspa.org brand kit) with a soft sage glow, plus the label. */
export function PoweredByKaspa({ className = "" }: { className?: string }) {
  return (
    <span
      className={"inline-flex items-center gap-2.5 " + className}
      data-powered-by-kaspa=""
      role="img"
      aria-label="Powered by Kaspa"
    >
      <span
        className="relative inline-flex h-7 w-7 flex-none items-center justify-center rounded-full"
        style={{ filter: "drop-shadow(0 0 8px rgba(114, 185, 168, 0.5))" }}
        aria-hidden
      >
        <span
          className="pointer-events-none absolute -inset-2 rounded-full"
          style={{ background: "radial-gradient(circle, rgba(114, 185, 168, 0.28), transparent 70%)" }}
        />
        <KaspaCoinMark className="relative h-7 w-7" />
      </span>
      <span className="text-xs font-semibold uppercase tracking-[0.22em] text-[#F1F6F5] sm:text-[13px]" aria-hidden>
        Powered by Kaspa
      </span>
    </span>
  );
}
