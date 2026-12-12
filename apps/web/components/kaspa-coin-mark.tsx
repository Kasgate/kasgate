import { KASPA_COIN_CIRCLE, KASPA_COIN_INNER, KASPA_COIN_PATH, KASPA_COIN_VIEWBOX, KASPA_GREEN } from "@/lib/kaspa-brand";

/** The official Kaspa coin brand mark (kaspa.org brand kit, "Icon / Green"), rendered as an inline SVG (no innerHTML). */
export function KaspaCoinMark({ className, title }: { className?: string; title?: string }) {
  return (
    <svg
      viewBox={KASPA_COIN_VIEWBOX}
      className={className}
      role={title ? "img" : undefined}
      aria-label={title}
      aria-hidden={title ? undefined : true}
      focusable="false"
      data-kaspa-coin-mark=""
    >
      <circle cx={KASPA_COIN_CIRCLE.cx} cy={KASPA_COIN_CIRCLE.cy} r={KASPA_COIN_CIRCLE.r} fill={KASPA_COIN_INNER} />
      <path d={KASPA_COIN_PATH} fill={KASPA_GREEN} />
    </svg>
  );
}
