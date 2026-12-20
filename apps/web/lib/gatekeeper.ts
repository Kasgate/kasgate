import { KASPA_NETWORK } from "./config";
import { formatKas } from "./sompi";

export type PublicHealthStatus = "healthy" | "degraded" | "down" | "offline";

export type PublicHealthNetwork = "kaspa:testnet-10" | "kaspa:mainnet";

const VALID_NETWORKS: ReadonlySet<string> = new Set<PublicHealthNetwork>(["kaspa:testnet-10", "kaspa:mainnet"]);

function isPublicHealthNetwork(value: unknown): value is PublicHealthNetwork {
  return typeof value === "string" && VALID_NETWORKS.has(value);
}

export interface PublicHealthCheck {
  target: string;
  kind: string;
  ok: boolean;
  latency_ms: number;
  status_code: number | null;
  payment_mode: string;
  amount_sompi: number;
  checked_at: string;
  error?: string | null;
}

export interface PublicHealthFeed {
  status: PublicHealthStatus;
  network: PublicHealthNetwork;
  updated_at: string;
  canary_interval_seconds: number;
  uptime_24h_pct: number;
  spend_today_sompi: number;
  daily_cap_sompi: number;
  last_24h_runs: number;
  checks: PublicHealthCheck[];
}

const VALID_STATUSES: ReadonlySet<string> = new Set<PublicHealthStatus>(["healthy", "degraded", "down", "offline"]);
export const MAX_CHECK_ERROR_CHARS = 240;

function isFiniteNonNeg(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function truncateError(error: string | null | undefined): string | null {
  if (error == null) return null;
  const trimmed = error.trim();
  if (trimmed === "") return null;
  return trimmed.length > MAX_CHECK_ERROR_CHARS ? `${trimmed.slice(0, MAX_CHECK_ERROR_CHARS - 1)}…` : trimmed;
}

function parseCheck(raw: unknown): PublicHealthCheck | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.target !== "string" || r.target.trim() === "") return null;
  if (typeof r.kind !== "string" || r.kind.trim() === "") return null;
  if (typeof r.ok !== "boolean") return null;
  if (!isFiniteNonNeg(r.latency_ms)) return null;
  if (r.status_code !== null && (typeof r.status_code !== "number" || !Number.isInteger(r.status_code))) return null;
  if (typeof r.payment_mode !== "string") return null;
  if (!isFiniteNonNeg(r.amount_sompi)) return null;
  if (typeof r.checked_at !== "string" || r.checked_at.trim() === "") return null;
  if (r.error !== undefined && r.error !== null && typeof r.error !== "string") return null;

  return {
    target: r.target,
    kind: r.kind,
    ok: r.ok,
    latency_ms: Math.round(r.latency_ms),
    status_code: r.status_code,
    payment_mode: r.payment_mode,
    amount_sompi: Math.round(r.amount_sompi),
    checked_at: r.checked_at,
    error: truncateError(r.error),
  };
}

/** Clean fallback payload returned when GATEKEEPER_HEALTH_URL is unset or unreachable. Reports the build's configured network. */
export function offlineHealthFeed(now: Date = new Date(), network: PublicHealthNetwork = KASPA_NETWORK): PublicHealthFeed {
  return {
    status: "offline",
    network,
    updated_at: now.toISOString(),
    canary_interval_seconds: 0,
    uptime_24h_pct: 0,
    spend_today_sompi: 0,
    daily_cap_sompi: 0,
    last_24h_runs: 0,
    checks: [],
  };
}

/** Validates an upstream health feed payload against the PublicHealthFeed contract. Returns null if malformed. */
export function parsePublicHealthFeed(raw: unknown): PublicHealthFeed | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.status !== "string" || !VALID_STATUSES.has(r.status)) return null;
  if (!isPublicHealthNetwork(r.network)) return null;
  if (typeof r.updated_at !== "string" || r.updated_at.trim() === "") return null;
  if (!isFiniteNonNeg(r.canary_interval_seconds)) return null;
  if (!isFiniteNonNeg(r.uptime_24h_pct)) return null;
  if (!isFiniteNonNeg(r.spend_today_sompi)) return null;
  if (!isFiniteNonNeg(r.daily_cap_sompi)) return null;
  if (!isFiniteNonNeg(r.last_24h_runs)) return null;
  if (!Array.isArray(r.checks)) return null;

  const checks: PublicHealthCheck[] = [];
  for (const item of r.checks) {
    const parsed = parseCheck(item);
    if (!parsed) return null;
    checks.push(parsed);
  }

  return {
    status: r.status as PublicHealthStatus,
    network: r.network,
    updated_at: r.updated_at,
    canary_interval_seconds: Math.round(r.canary_interval_seconds),
    uptime_24h_pct: Math.min(100, Math.max(0, Number(r.uptime_24h_pct.toFixed(2)))),
    spend_today_sompi: Math.round(r.spend_today_sompi),
    daily_cap_sompi: Math.round(r.daily_cap_sompi),
    last_24h_runs: Math.round(r.last_24h_runs),
    checks,
  };
}

/** Percentage of daily spend cap used, clamped to 0..100. Returns 0 when cap is 0. */
export function spendUtilizationPct(spendSompi: number, capSompi: number): number {
  if (!Number.isFinite(spendSompi) || !Number.isFinite(capSompi) || capSompi <= 0) return 0;
  const pct = (Math.max(0, spendSompi) / capSompi) * 100;
  return Math.min(100, Math.max(0, Number(pct.toFixed(1))));
}

/** Formats a numeric sompi value as a KAS string safely. */
export function formatNumericSompiAsKas(sompi: number, minFraction = 2): string {
  if (!Number.isFinite(sompi) || sompi < 0) return formatKas(0n, minFraction);
  return formatKas(BigInt(Math.round(sompi)), minFraction);
}
