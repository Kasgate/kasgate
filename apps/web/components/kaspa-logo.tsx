import { KASPA_COIN_CIRCLE, KASPA_COIN_INNER, KASPA_COIN_PATH, KASPA_COIN_VIEWBOX, KASPA_GREEN } from "@/lib/kaspa-brand";

/**
 * KaspaLogo: the official Kaspa coin brand mark (K in a circle) from the kaspa.org brand kit,
 * rendered as a reusable inline SVG. Geometry comes from lib/kaspa-brand, copied verbatim from
 * the official "Icon / Green" asset, so nothing is redrawn and nothing is hotlinked.
 */
export function KaspaLogo({ className, title = "Kaspa" }: { className?: string; title?: string }) {
  return (
    <svg
      viewBox={KASPA_COIN_VIEWBOX}
      className={className}
      role="img"
      aria-label={title}
      focusable="false"
      data-kaspa-logo=""
    >
      <circle cx={KASPA_COIN_CIRCLE.cx} cy={KASPA_COIN_CIRCLE.cy} r={KASPA_COIN_CIRCLE.r} fill={KASPA_COIN_INNER} />
      <path d={KASPA_COIN_PATH} fill={KASPA_GREEN} />
    </svg>
  );
}
