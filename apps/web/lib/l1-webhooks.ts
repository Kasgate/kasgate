/**
 * Pure validation, formatting, and header parsing helpers for Kaspa L1 Webhooks.
 * Safe to import from both client components and Next.js server route handlers.
 */

export const L1_WEBHOOK_EVENTS = ["utxo.incoming", "utxo.outgoing", "utxo.confirmed"] as const;
export type L1WebhookEventType = (typeof L1_WEBHOOK_EVENTS)[number];

export const L1_WEBHOOK_PATCH_STATUSES = ["active", "paused"] as const;
export type L1WebhookPatchStatus = (typeof L1_WEBHOOK_PATCH_STATUSES)[number];

export const L1_WEBHOOK_BILLING_MODES = ["prepaid", "402"] as const;
export type L1WebhookBillingMode = (typeof L1_WEBHOOK_BILLING_MODES)[number];

export const L1_WEBHOOK_MIN_CONFIRMATIONS_MIN = 1;
export const L1_WEBHOOK_MIN_CONFIRMATIONS_MAX = 1000;
export const L1_WEBHOOK_DELIVERIES_DEFAULT_LIMIT = 25;
export const L1_WEBHOOK_DELIVERIES_MAX_LIMIT = 100;

export interface L1WebhookSubscription {
  id: string;
  address: string;
  target_url: string;
  events: string[];
  min_confirmations: number;
  status: string;
  billing_mode: string;
  paid_until: string | null;
  deliveries_used: number;
  deliveries_quota: number;
  consecutive_failures: number;
  last_polled_at: string | null;
  created_at: string;
}

export interface L1WebhookLimits {
  max_active: number;
  create_fee_sompi: string | number;
  window_days: number;
  deliveries_quota: number;
}

export interface L1WebhookSubscriptionsResponse {
  subscriptions: L1WebhookSubscription[];
  limits: L1WebhookLimits | null;
  unavailable?: boolean;
}

export interface L1WebhookCreateResponse {
  subscription: L1WebhookSubscription;
  signing_secret: string;
}

export interface L1WebhookDelivery {
  id: string;
  event_id: string;
  event_type: string;
  status: string;
  attempts: number;
  last_http_status: number | null;
  last_error: string | null;
  delivered_at: string | null;
  created_at: string;
}

export interface L1WebhookDeliveriesResponse {
  deliveries: L1WebhookDelivery[];
}

export interface L1WebhookTestResponse {
  delivery: L1WebhookDelivery;
}

export interface ParsedPaymentRequired {
  raw: string | null;
  decoded: Record<string, unknown> | null;
  amountSompi: string | null;
  payTo: string | null;
  memo: string | null;
  network: string | null;
  message: string | null;
}

const STRICT_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const KASPA_MAINNET_ADDRESS_RE = /^kaspa:[a-z0-9]{40,90}$/;
const KASPA_TESTNET_ADDRESS_RE = /^kaspatest:[a-z0-9]{40,90}$/;
const CONTROL_CHAR_RE = /[\r\n\x00-\x1f\x7f]/;

/** Strict canonical UUID check to prevent path traversal on dynamic route params. */
export function isStrictUuid(value: unknown): value is string {
  return typeof value === "string" && STRICT_UUID_RE.test(value.trim());
}

/** Validates an https:// webhook target URL. */
export function isValidL1WebhookTargetUrl(value: unknown): value is string {
  if (typeof value !== "string") return false;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 2048 || /\s/.test(trimmed)) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" && parsed.hostname.length > 0;
  } catch {
    return false;
  }
}

/** Validates a Kaspa address, optionally enforcing the active network prefix. */
export function isValidKaspaL1Address(value: unknown, isTestnet?: boolean): value is string {
  if (typeof value !== "string") return false;
  const trimmed = value.trim().toLowerCase();
  if (isTestnet === true) return KASPA_TESTNET_ADDRESS_RE.test(trimmed);
  if (isTestnet === false) return KASPA_MAINNET_ADDRESS_RE.test(trimmed);
  return KASPA_MAINNET_ADDRESS_RE.test(trimmed) || KASPA_TESTNET_ADDRESS_RE.test(trimmed);
}

/** Validates a non-empty list of allowlisted Kaspa L1 webhook events (deduplicated). */
export function validateL1WebhookEvents(
  value: unknown,
): { ok: true; events: L1WebhookEventType[] } | { ok: false; error: string } {
  if (!Array.isArray(value) || value.length === 0) {
    return { ok: false, error: "Select at least one webhook event" };
  }
  const seen = new Set<L1WebhookEventType>();
  for (const item of value) {
    if (typeof item !== "string" || !(L1_WEBHOOK_EVENTS as readonly string[]).includes(item)) {
      return { ok: false, error: "Unknown webhook event: " + String(item) };
    }
    seen.add(item as L1WebhookEventType);
  }
  return { ok: true, events: Array.from(seen) };
}

/** Validates min_confirmations as an integer between 1 and 1000 inclusive. */
export function validateMinConfirmations(
  value: unknown,
): { ok: true; value: number } | { ok: false; error: string } {
  const n = typeof value === "string" && /^\d{1,4}$/.test(value.trim()) ? Number(value.trim()) : value;
  if (
    typeof n !== "number" ||
    !Number.isInteger(n) ||
    n < L1_WEBHOOK_MIN_CONFIRMATIONS_MIN ||
    n > L1_WEBHOOK_MIN_CONFIRMATIONS_MAX
  ) {
    return {
      ok: false,
      error: `min_confirmations must be a whole number between ${L1_WEBHOOK_MIN_CONFIRMATIONS_MIN} and ${L1_WEBHOOK_MIN_CONFIRMATIONS_MAX}`,
    };
  }
  return { ok: true, value: n };
}

/** Validates optional billing_mode ("prepaid" | "402"). */
export function validateBillingMode(
  value: unknown,
): { ok: true; value?: L1WebhookBillingMode } | { ok: false; error: string } {
  if (value === undefined || value === null || value === "") return { ok: true, value: undefined };
  if (typeof value === "string" && (L1_WEBHOOK_BILLING_MODES as readonly string[]).includes(value)) {
    return { ok: true, value: value as L1WebhookBillingMode };
  }
  return { ok: false, error: "billing_mode must be prepaid or 402" };
}

/** Validates optional PATCH status ("active" | "paused"). */
export function validatePatchStatus(
  value: unknown,
): { ok: true; value?: L1WebhookPatchStatus } | { ok: false; error: string } {
  if (value === undefined) return { ok: true, value: undefined };
  if (typeof value === "string" && (L1_WEBHOOK_PATCH_STATUSES as readonly string[]).includes(value)) {
    return { ok: true, value: value as L1WebhookPatchStatus };
  }
  return { ok: false, error: "status must be active or paused" };
}

/** Clamps a deliveries limit query parameter to 1..100, defaulting to 25. */
export function clampDeliveriesLimit(raw: string | null): number {
  if (raw === null || raw.trim() === "") return L1_WEBHOOK_DELIVERIES_DEFAULT_LIMIT;
  if (!/^\d{1,5}$/.test(raw.trim())) return L1_WEBHOOK_DELIVERIES_DEFAULT_LIMIT;
  const parsed = Number(raw.trim());
  if (!Number.isFinite(parsed) || parsed < 1) return 1;
  return Math.min(parsed, L1_WEBHOOK_DELIVERIES_MAX_LIMIT);
}

/** Sanitizes an outbound payment header value (X-KasGate-Prepaid or PAYMENT-SIGNATURE). */
export function sanitizePaymentHeader(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 4096 || CONTROL_CHAR_RE.test(trimmed)) return null;
  return trimmed;
}

function tryDecodeJsonHeader(raw: string): Record<string, unknown> | null {
  try {
    const direct = JSON.parse(raw) as unknown;
    if (direct && typeof direct === "object" && !Array.isArray(direct)) return direct as Record<string, unknown>;
  } catch {
    /* try base64url / base64 next */
  }
  try {
    const normalized = raw.replace(/-/g, "+").replace(/_/g, "/");
    const padded = normalized + "=".repeat((4 - (normalized.length % 4)) % 4);
    const decodedStr =
      typeof atob === "function"
        ? atob(padded)
        : Buffer.from(padded, "base64").toString("utf8");
    const parsed = JSON.parse(decodedStr) as unknown;
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed as Record<string, unknown>;
  } catch {
    /* keep null */
  }
  return null;
}

function pickString(obj: Record<string, unknown> | null, keys: readonly string[]): string | null {
  if (!obj) return null;
  for (const key of keys) {
    const val = obj[key];
    if (typeof val === "string" && val.trim()) return val.trim();
    if (typeof val === "number" && Number.isFinite(val)) return String(val);
  }
  return null;
}

/**
 * Extracts human-readable payment challenge details from a 402 PAYMENT-REQUIRED header
 * (plain JSON or base64/base64url JSON) and optional response JSON body.
 */
export function parsePaymentRequiredHeader(
  header: string | null | undefined,
  body?: unknown,
): ParsedPaymentRequired {
  const raw = typeof header === "string" && header.trim() ? header.trim() : null;
  const bodyObj = body && typeof body === "object" && !Array.isArray(body) ? (body as Record<string, unknown>) : null;
  const decoded = raw ? tryDecodeJsonHeader(raw) : null;

  let firstAccept: Record<string, unknown> | null = null;
  const accepts = decoded?.accepts ?? bodyObj?.accepts;
  if (Array.isArray(accepts) && accepts.length > 0 && accepts[0] && typeof accepts[0] === "object") {
    firstAccept = accepts[0] as Record<string, unknown>;
  }

  const amountSompi =
    pickString(firstAccept, ["amount", "maxAmountRequired", "amount_sompi", "price_sompi"]) ??
    pickString(decoded, ["amount", "amount_sompi", "create_fee_sompi", "price_sompi"]) ??
    pickString(bodyObj, ["amount", "amount_sompi", "create_fee_sompi", "price_sompi"]);

  const payTo =
    pickString(firstAccept, ["payTo", "pay_to", "address"]) ??
    pickString(decoded, ["payTo", "pay_to", "address"]) ??
    pickString(bodyObj, ["payTo", "pay_to", "address"]);

  const memo =
    pickString(firstAccept, ["memo", "resource", "description"]) ??
    pickString(decoded, ["memo", "resource", "description"]) ??
    pickString(bodyObj, ["memo", "resource", "description"]);

  const network =
    pickString(firstAccept, ["network"]) ??
    pickString(decoded, ["network"]) ??
    pickString(bodyObj, ["network"]);

  const message =
    pickString(bodyObj, ["error", "detail", "message"]) ??
    pickString(decoded, ["error", "message"]);

  return { raw, decoded, amountSompi, payTo, memo, network, message };
}

/** Formats sompi (integer or decimal string) as KAS with up to 4 decimal places. */
export function formatSompiAsKas(sompi: string | number | null | undefined): string {
  if (sompi === null || sompi === undefined) return "0 KAS";
  const str = String(sompi).trim();
  if (!/^\d+$/.test(str)) return "0 KAS";
  const kas = Number(str) / 1e8;
  if (!Number.isFinite(kas)) return "0 KAS";
  return kas.toFixed(4).replace(/\.?0+$/, "") + " KAS";
}

/** Shortens long addresses or IDs while keeping prefix and suffix visible. */
export function truncateMiddle(value: string, head = 16, tail = 8): string {
  if (value.length <= head + tail + 3) return value;
  return value.slice(0, head) + "..." + value.slice(-tail);
}
