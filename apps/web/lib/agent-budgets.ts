import { IS_TESTNET } from "./config";
/**
 * Pure helpers for scoped agent budget keys (dashboard panel and BFF validation).
 * Amounts are converted between KAS and sompi with integer maths only (1 KAS = 100,000,000 sompi).
 */

export const AGENT_BUDGET_KEY_PREFIX = "kgb_";
export const AGENT_BUDGET_LABEL_MAX = 120;
export const AGENT_BUDGET_MAX_SLUGS = 50;
export const AGENT_BUDGET_SLUG_MAX = 100;
/** Largest sompi amount that survives JSON number round trips exactly. */
export const AGENT_BUDGET_MAX_SOMPI = BigInt(Number.MAX_SAFE_INTEGER);

const SOMPI_PER_KAS = 100_000_000n;
const STRICT_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SLUG_RE = /^[a-z0-9][a-z0-9._-]{0,99}$/;

export interface AgentBudgetKey {
  id: string;
  key_prefix: string;
  label: string;
  max_per_call_sompi: number | string;
  daily_limit_sompi: number | string;
  total_limit_sompi: number | string;
  spent_today_sompi: number | string;
  spent_total_sompi: number | string;
  allowed_endpoint_slugs: string[] | null;
  expires_at: string | null;
  status: string;
  created_at: string | null;
  last_used_at: string | null;
}

export interface AgentBudgetKeysResponse {
  keys: AgentBudgetKey[];
  unavailable?: boolean;
}

export interface AgentBudgetCreateResponse {
  key: string;
  item: AgentBudgetKey;
}

export interface AgentBudgetCreatePayload {
  label: string;
  max_per_call_sompi: number;
  daily_limit_sompi: number;
  total_limit_sompi: number;
  allowed_endpoint_slugs?: string[];
  expires_at?: string | null;
}

export type Check<T> = { ok: true; value: T } | { ok: false; error: string };

/** Canonical UUID check used on `key_id` path segments (blocks path traversal and junk). */
export function isAgentBudgetKeyId(value: unknown): value is string {
  return typeof value === "string" && STRICT_UUID_RE.test(value);
}

/**
 * Parses a KAS decimal string into sompi with integer maths only. Accepts "1", "0.5", ".25", "1,000.5".
 * Returns null for empty, negative, zero, more than 8 decimals, or out of range values.
 */
export function kasInputToSompi(input: unknown): bigint | null {
  if (typeof input !== "string" && typeof input !== "number") return null;
  let value = String(input).trim().replace(/\s+/g, "");
  if (value === "") return null;
  if (value.includes(",")) {
    if (!/^\d{1,3}(,\d{3})+(\.\d*)?$/.test(value)) return null;
    value = value.replace(/,/g, "");
  }
  const match = /^(\d*)(?:\.(\d{0,8}))?$/.exec(value);
  if (!match) return null;
  const whole = match[1] ?? "";
  const frac = match[2] ?? "";
  if (whole === "" && frac === "") return null;
  const sompi = BigInt(whole === "" ? "0" : whole) * SOMPI_PER_KAS + BigInt(frac.padEnd(8, "0") || "0");
  if (sompi <= 0n || sompi > AGENT_BUDGET_MAX_SOMPI) return null;
  return sompi;
}

/** Exact sompi to plain KAS decimal string (no grouping), e.g. 60000000n -> "0.6". */
export function sompiToKasExact(sompi: bigint | number | string | null | undefined): string {
  const value = toSompiBigInt(sompi);
  if (value === null) return "0";
  const negative = value < 0n;
  const abs = negative ? -value : value;
  const whole = abs / SOMPI_PER_KAS;
  const frac = (abs % SOMPI_PER_KAS).toString().padStart(8, "0").replace(/0+$/, "");
  return (negative ? "-" : "") + whole.toString() + (frac ? "." + frac : "");
}

/** Exact sompi to grouped KAS display string with at least 2 decimals. */
export function formatSompiAsKas(sompi: bigint | number | string | null | undefined): string {
  const plain = sompiToKasExact(sompi);
  const negative = plain.startsWith("-");
  const body = negative ? plain.slice(1) : plain;
  const [whole = "0", frac = ""] = body.split(".");
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return (negative ? "-" : "") + grouped + "." + frac.padEnd(2, "0");
}

/** Normalises a sompi value from the API (number or digit string) to BigInt, or null. */
export function toSompiBigInt(value: unknown): bigint | null {
  if (typeof value === "bigint") return value;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) return null;
    return BigInt(value);
  }
  if (typeof value === "string" && /^-?\d{1,20}$/.test(value.trim())) return BigInt(value.trim());
  return null;
}

/** Validates a positive integer sompi cap from a request body. */
export function parseSompiCap(value: unknown, field: string): Check<bigint> {
  let parsed: bigint | null = null;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) return { ok: false, error: field + " must be a positive integer number of sompi" };
    parsed = BigInt(value);
  } else if (typeof value === "string" && /^\d{1,16}$/.test(value.trim())) {
    parsed = BigInt(value.trim());
  }
  if (parsed === null) return { ok: false, error: field + " must be a positive integer number of sompi" };
  if (parsed <= 0n) return { ok: false, error: field + " must be greater than zero" };
  if (parsed > AGENT_BUDGET_MAX_SOMPI) return { ok: false, error: field + " is too large" };
  return { ok: true, value: parsed };
}

/** Checks max per call <= daily <= total. */
export function validateCapOrdering(maxPerCall: bigint, daily: bigint, total: bigint): Check<true> {
  if (maxPerCall > daily) return { ok: false, error: "max_per_call_sompi must not exceed daily_limit_sompi" };
  if (daily > total) return { ok: false, error: "daily_limit_sompi must not exceed total_limit_sompi" };
  return { ok: true, value: true };
}

export function validateLabel(value: unknown): Check<string> {
  if (typeof value !== "string") return { ok: false, error: "label is required" };
  const label = value.trim();
  if (label.length === 0) return { ok: false, error: "label is required" };
  if (label.length > AGENT_BUDGET_LABEL_MAX) {
    return { ok: false, error: "label must be at most " + AGENT_BUDGET_LABEL_MAX + " characters" };
  }
  if (/[\u0000-\u001f\u007f]/.test(label)) return { ok: false, error: "label contains invalid characters" };
  return { ok: true, value: label };
}

/** Parses a comma, space, or newline separated slug list (or an array) into trimmed, lowercased, deduped slugs. */
export function parseEndpointSlugs(input: unknown): Check<string[]> {
  if (input === undefined || input === null) return { ok: true, value: [] };
  let parts: unknown[];
  if (typeof input === "string") parts = input.split(/[\s,]+/);
  else if (Array.isArray(input)) parts = input;
  else return { ok: false, error: "allowed_endpoint_slugs must be a list of slugs" };
  const out: string[] = [];
  for (const part of parts) {
    if (typeof part !== "string") return { ok: false, error: "allowed_endpoint_slugs must contain only strings" };
    const slug = part.trim().toLowerCase();
    if (slug === "") continue;
    if (!SLUG_RE.test(slug)) return { ok: false, error: "invalid endpoint slug: " + slug.slice(0, 40) };
    if (!out.includes(slug)) out.push(slug);
  }
  if (out.length > AGENT_BUDGET_MAX_SLUGS) {
    return { ok: false, error: "allowed_endpoint_slugs accepts at most " + AGENT_BUDGET_MAX_SLUGS + " slugs" };
  }
  return { ok: true, value: out };
}

const ISO_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$/;

/** Validates an optional ISO 8601 expiry with timezone. Null, undefined, or empty means no expiry. */
export function validateExpiresAt(value: unknown, now: number = Date.now()): Check<string | null> {
  if (value === undefined || value === null) return { ok: true, value: null };
  if (typeof value !== "string") return { ok: false, error: "expires_at must be an ISO 8601 timestamp or null" };
  const trimmed = value.trim();
  if (trimmed === "") return { ok: true, value: null };
  if (!ISO_RE.test(trimmed)) return { ok: false, error: "expires_at must be an ISO 8601 timestamp with a timezone" };
  const time = Date.parse(trimmed);
  if (Number.isNaN(time)) return { ok: false, error: "expires_at is not a valid date" };
  if (time <= now) return { ok: false, error: "expires_at must be in the future" };
  return { ok: true, value: new Date(time).toISOString() };
}

/** Validates a full create body and returns the clean payload to forward to the gateway. */
export function validateCreateBody(body: Record<string, unknown>, now: number = Date.now()): Check<AgentBudgetCreatePayload> {
  const label = validateLabel(body.label);
  if (!label.ok) return label;
  const maxPerCall = parseSompiCap(body.max_per_call_sompi, "max_per_call_sompi");
  if (!maxPerCall.ok) return maxPerCall;
  const daily = parseSompiCap(body.daily_limit_sompi, "daily_limit_sompi");
  if (!daily.ok) return daily;
  const total = parseSompiCap(body.total_limit_sompi, "total_limit_sompi");
  if (!total.ok) return total;
  const order = validateCapOrdering(maxPerCall.value, daily.value, total.value);
  if (!order.ok) return order;
  const slugs = parseEndpointSlugs(body.allowed_endpoint_slugs);
  if (!slugs.ok) return slugs;
  const expires = validateExpiresAt(body.expires_at, now);
  if (!expires.ok) return expires;

  const payload: AgentBudgetCreatePayload = {
    label: label.value,
    max_per_call_sompi: Number(maxPerCall.value),
    daily_limit_sompi: Number(daily.value),
    total_limit_sompi: Number(total.value),
    expires_at: expires.value,
  };
  if (slugs.value.length > 0) payload.allowed_endpoint_slugs = slugs.value;
  return { ok: true, value: payload };
}

/** Spend as a percentage of the limit, clamped to 0..100, rounded to one decimal. */
export function spendPercent(spent: unknown, limit: unknown): number {
  const s = toSompiBigInt(spent);
  const l = toSompiBigInt(limit);
  if (s === null || l === null || l <= 0n || s <= 0n) return 0;
  if (s >= l) return 100;
  return Number((s * 1000n) / l) / 10;
}

export type AgentBudgetDisplayStatus = "active" | "revoked" | "expired";

/** Display status: revoked wins, then explicit expired status or a past expiry. */
export function displayStatus(
  key: Pick<AgentBudgetKey, "status" | "expires_at">,
  now: number = Date.now(),
): AgentBudgetDisplayStatus {
  const status = typeof key.status === "string" ? key.status.trim().toLowerCase() : "";
  if (status === "revoked") return "revoked";
  if (status === "expired") return "expired";
  if (key.expires_at) {
    const t = Date.parse(key.expires_at);
    if (!Number.isNaN(t) && t <= now) return "expired";
  }
  return "active";
}

/** Builds the quick config snippet for MCP clients and local safety caps. */
export function buildAgentBudgetEnvSnippet(opts: {
  key?: string | null;
  maxPerCallKas?: string | null;
  dailyLimitKas?: string | null;
}): string {
  const key = opts.key && opts.key.trim() ? opts.key.trim() : "kgb_your_key_here";
  const perCall = opts.maxPerCallKas && opts.maxPerCallKas.trim() ? opts.maxPerCallKas.trim() : "0.5";
  const daily = opts.dailyLimitKas && opts.dailyLimitKas.trim() ? opts.dailyLimitKas.trim() : "5";
  return [
    "export KASGATE_AGENT_BUDGET_KEY=" + key,
    "export KASGATE_MAX_PER_CALL_KAS=" + perCall,
    "export KASGATE_DAILY_LIMIT_KAS=" + daily,
  ].join("\n");
}

export const MCP_CLAUDE_CODE_INSTALL = IS_TESTNET
  ? "claude mcp add kasgate -s user -e KASGATE_NETWORK=testnet-10 -- npx -y @kasgate/mcp-server@latest --network testnet-10"
  : "claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest";
export const MCP_GENERIC_INSTALL = IS_TESTNET
  ? "KASGATE_NETWORK=testnet-10 npx -y @kasgate/mcp-server --network testnet-10"
  : "npx -y @kasgate/mcp-server";
