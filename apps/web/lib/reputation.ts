import type { Reputation } from "./types";

/** Score thresholds offered by the directory filter (kasgate-reputation-v1: 0-100). */
export const MIN_SCORE_OPTIONS = [25, 50, 70, 90] as const;

export interface ReputationView {
  /** Integer 0-100, or null while the seller is still "New". */
  score: number | null;
  successRate?: number;
  paidCalls30d?: number;
  distinctPayers30d?: number;
  tenureDays?: number;
  updatedAt?: string;
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

/**
 * Normalizes a `reputation` object from the gateway. Returns null when the field is absent
 * (gateways before Phase 2A) or the score is malformed, so the UI shows nothing rather than a guess.
 */
export function readReputation(raw: Reputation | null | undefined): ReputationView | null {
  if (!raw || typeof raw !== "object") return null;
  const { score } = raw as { score?: unknown };
  let normalizedScore: number | null;
  if (score === null) normalizedScore = null;
  else if (typeof score === "number" && Number.isInteger(score) && score >= 0 && score <= 100) normalizedScore = score;
  else return null;

  const view: ReputationView = { score: normalizedScore };
  const r = raw as unknown as Record<string, unknown>;
  if (typeof r.success_rate === "number" && Number.isFinite(r.success_rate) && r.success_rate >= 0 && r.success_rate <= 1) view.successRate = r.success_rate;
  if (isCount(r.paid_calls_30d)) view.paidCalls30d = r.paid_calls_30d;
  if (isCount(r.distinct_payers_30d)) view.distinctPayers30d = r.distinct_payers_30d;
  if (isCount(r.tenure_days)) view.tenureDays = r.tenure_days;
  if (typeof r.updated_at === "string" && !Number.isNaN(Date.parse(r.updated_at))) view.updatedAt = r.updated_at;
  return view;
}

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
}

/** Tooltip lines built only from fields the gateway actually sent. */
export function reputationDetails(view: ReputationView): string[] {
  const lines: string[] = [];
  if (view.score === null) lines.push("New seller: not enough paid calls from distinct payers to score yet");
  if (view.successRate !== undefined) lines.push(`Success rate ${(view.successRate * 100).toFixed(1)}%`);
  if (view.paidCalls30d !== undefined) lines.push(`${plural(view.paidCalls30d, "paid call", "paid calls")} in the last 30 days`);
  if (view.distinctPayers30d !== undefined) lines.push(plural(view.distinctPayers30d, "distinct payer", "distinct payers"));
  if (view.tenureDays !== undefined) lines.push(`Tenure ${plural(view.tenureDays, "day", "days")}`);
  return lines;
}

/** Parses `?min_score=` (integer 0-100). Anything else means no filter. */
export function parseMinScore(value: string | string[] | null | undefined): number | null {
  const v = Array.isArray(value) ? value[0] : value;
  if (typeof v !== "string" || !/^\d{1,3}$/.test(v)) return null;
  const n = Number(v);
  return n <= 100 ? n : null;
}

/** Same rule as GET /v1/catalog?min_score=N: null or missing scores are excluded once a minimum is set. */
export function meetsMinScore(raw: Reputation | null | undefined, minScore: number | null): boolean {
  if (minScore === null) return true;
  const view = readReputation(raw);
  return view !== null && view.score !== null && view.score >= minScore;
}

export function scoreTone(score: number | null): string {
  if (score === null) return "border-zinc-700 bg-zinc-900 text-zinc-300";
  if (score >= 80) return "border-emerald-800 bg-emerald-500/10 text-emerald-300";
  if (score >= 50) return "border-amber-800 bg-amber-500/10 text-amber-300";
  return "border-red-900 bg-red-500/10 text-red-300";
}
