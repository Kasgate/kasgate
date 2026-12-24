import { formatKas } from "./sompi";

/**
 * Pricing abuse resistance signals on a public directory item (GET /v1/directory and
 * GET /.well-known/kasrelay.json). All seven fields are optional, so older gateway
 * responses without them normalize to quiet defaults and show no warnings.
 */
export interface DirectoryTrustSource {
  price_sompi?: unknown;
  price_updated_at?: unknown;
  previous_price_sompi?: unknown;
  price_spike_warning?: unknown;
  circuit_broken?: unknown;
  circuit_broken_until?: unknown;
  reputation_score?: unknown;
  dispute_count_30d?: unknown;
}

export interface DirectoryTrust {
  priceSpikeWarning: boolean;
  circuitBroken: boolean;
  /** Integer 0..100, 100 when absent or invalid. */
  reputationScore: number;
  /** Non negative integer, 0 when absent or invalid. */
  disputeCount30d: number;
  previousPriceSompi: string | null;
  priceUpdatedAt: string | null;
  circuitBrokenUntil: string | null;
  /** True when the reputation line should be shown (score below 100 or any dispute). */
  showReputation: boolean;
}

const ISO_RE = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$/;

/** Positive integer sompi (number or digit string) as a decimal string, else null. */
export function positiveSompi(value: unknown): string | null {
  if (typeof value === "number") {
    return Number.isSafeInteger(value) && value > 0 ? String(value) : null;
  }
  if (typeof value === "string" && /^\d{1,20}$/.test(value.trim())) {
    const digits = value.trim().replace(/^0+(?=\d)/, "");
    return digits !== "0" ? digits : null;
  }
  return null;
}

/** Valid ISO 8601 timestamp string, else null. */
export function isoTimestamp(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const v = value.trim();
  if (!ISO_RE.test(v) || Number.isNaN(Date.parse(v))) return null;
  return v;
}

/** UTC label like "2026-12-24 07:05 UTC", or null when the input is not a valid timestamp. */
export function formatUtc(value: unknown): string | null {
  const iso = isoTimestamp(value);
  if (iso === null) return null;
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/.test(iso);
  const d = new Date(hasZone ? iso : `${iso.replace(" ", "T")}Z`);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ${p(d.getUTCHours())}:${p(d.getUTCMinutes())} UTC`;
}

function normalizeScore(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value)) return 100;
  return Math.round(Math.min(100, Math.max(0, value)));
}

function normalizeDisputes(value: unknown): number {
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0) return 0;
  return value;
}

export function readDirectoryTrust(item: DirectoryTrustSource | null | undefined): DirectoryTrust {
  const src: DirectoryTrustSource = item && typeof item === "object" ? item : {};
  const reputationScore = normalizeScore(src.reputation_score);
  const disputeCount30d = normalizeDisputes(src.dispute_count_30d);
  return {
    priceSpikeWarning: src.price_spike_warning === true,
    circuitBroken: src.circuit_broken === true,
    reputationScore,
    disputeCount30d,
    previousPriceSompi: positiveSompi(src.previous_price_sompi),
    priceUpdatedAt: isoTimestamp(src.price_updated_at),
    circuitBrokenUntil: isoTimestamp(src.circuit_broken_until),
    showReputation: reputationScore < 100 || disputeCount30d > 0,
  };
}

/** Subtext for the Price spike badge, e.g. "Price changed from 0.50 KAS to 1.50 KAS. Updated 2026-12-24 07:00 UTC". */
export function priceSpikeDetail(item: DirectoryTrustSource | null | undefined): string {
  const t = readDirectoryTrust(item);
  const current = positiveSompi(item && typeof item === "object" ? item.price_sompi : undefined);
  const parts: string[] = [];
  if (t.previousPriceSompi !== null && current !== null) {
    parts.push(`Price changed from ${formatKas(t.previousPriceSompi)} KAS to ${formatKas(current)} KAS.`);
  } else if (t.previousPriceSompi !== null) {
    parts.push(`Previous price ${formatKas(t.previousPriceSompi)} KAS.`);
  } else {
    parts.push("The listed price rose sharply.");
  }
  const updated = formatUtc(t.priceUpdatedAt);
  if (updated !== null) parts.push(`Updated ${updated}.`);
  return parts.join(" ");
}

/** Subtext for the Paused badge. */
export function circuitBrokenDetail(item: DirectoryTrustSource | null | undefined): string {
  const until = formatUtc(readDirectoryTrust(item).circuitBrokenUntil);
  return until !== null
    ? `Circuit broken. New paid calls are paused until ${until}.`
    : "Circuit broken. New paid calls are paused while disputes are reviewed.";
}

/** "Reputation 82/100" */
export function reputationLabel(t: DirectoryTrust): string {
  return `Reputation ${t.reputationScore}/100`;
}

/** "3 disputes in 30d", or null when there are none. */
export function disputeLabel(t: DirectoryTrust): string | null {
  if (t.disputeCount30d <= 0) return null;
  return `${t.disputeCount30d.toLocaleString("en-US")} ${t.disputeCount30d === 1 ? "dispute" : "disputes"} in 30d`;
}
