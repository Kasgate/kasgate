import { siteUrl } from "./seo";
import { isKaspaPayAddress, type Check } from "./kasgate-pay";
import { formatFiatDisplay, isSupportedFiatCurrency, normalizeFiatCurrency, SUPPORTED_FIAT_CURRENCIES } from "./fiat-currency";

export { formatFiatDisplay };

/**
 * Shared types, strict validators, and plain-language checkout helpers for
 * KasGate Pay v2 shareable payment links (/pay/[slug]) and quote refresh.
 */

export const PAYMENT_LINK_AMOUNT_MODES = ["fixed", "custom"] as const;
export type PaymentLinkAmountMode = (typeof PAYMENT_LINK_AMOUNT_MODES)[number];

export const PAYMENT_LINK_STATUSES = ["active", "completed", "expired", "inactive"] as const;
export type PaymentLinkStatus = (typeof PAYMENT_LINK_STATUSES)[number];

export const PAYMENT_LINK_ASSETS = ["KAS", "USDC", "USDT"] as const;
export type PaymentLinkSettlementAsset = (typeof PAYMENT_LINK_ASSETS)[number];

export const PAY_DISPLAY_STATES = [
  "ready_to_pay",
  "payment_detected",
  "confirmed",
  "quote_expired",
  "underpaid",
  "failed",
  "refunded",
] as const;
export type PayDisplayState = (typeof PAY_DISPLAY_STATES)[number];

export interface PublicPaymentLink {
  id: string;
  slug: string;
  merchant_display_name: string;
  title: string;
  description?: string | null;
  amount_mode: PaymentLinkAmountMode;
  fiat_amount?: string | number | null;
  min_fiat_amount?: string | number | null;
  max_fiat_amount?: string | number | null;
  fiat_currency: string;
  settlement_asset: PaymentLinkSettlementAsset;
  reusable: boolean;
  status: PaymentLinkStatus;
  expires_at?: string | null;
}

export interface MerchantPaymentLink extends PublicPaymentLink {
  url?: string;
  is_active?: boolean;
  completed_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface PaySessionV2 {
  session_id: string;
  status?: string;
  display_state?: PayDisplayState;
  deposit_address?: string;
  quoted_sompi?: string | number | null;
  amount_usd?: string | number | null;
  rate_expires_at?: string | null;
  stablecoin_settlement?: StablecoinCheckoutBlock | null;
  fiat_currency?: string | null;
  fiat_amount?: string | number | null;
  usd_fiat_rate?: string | number | null;
  filing_currency?: string | null;
  kas_filing_rate_at_sale?: string | number | null;
  settlement_currency?: string | null;
  settlement_currency_note?: string | null;
  kas_usd_rate?: string | number | null;
  rate_usd_per_kas?: string | number | null;
  expires_at?: string | null;
  rate_locked_until?: string | null;
  underpaid_sompi?: string | number | null;
  underpaid_kas?: string | number | null;
  underpaid_fiat?: string | number | null;
  memo?: string | null;
  intent_id?: string | null;
  txid?: string | null;
  kas_tx_id?: string | null;
  /** Signed kasgate-receipt-v1 attached by the gateway once settled; null when receipt signing is off. */
  receipt?: Record<string, unknown> | string | null;
  settlement_asset?: string | null;
  merchant_display_name?: string | null;
  title?: string | null;
  [key: string]: unknown;
}

export interface StablecoinCheckoutOutput {
  role: "swap_deposit" | "protocol_fee" | string;
  address: string;
  amount_sompi: string | number;
}

export interface StablecoinCheckoutBlock {
  settlement_id?: string;
  rail?: string;
  status?: string;
  deposit_address?: string;
  swap_input_sompi?: string | number | null;
  treasury_address?: string;
  protocol_fee_sompi?: string | number | null;
  total_buyer_sompi?: string | number | null;
  outputs?: StablecoinCheckoutOutput[];
  buyer_refund_address?: string;
  quote_expires_at?: string;
  [key: string]: unknown;
}

export interface CreatePaymentLinkInput {
  title: string;
  description?: string;
  amount_mode: PaymentLinkAmountMode;
  fiat_amount?: string;
  min_fiat_amount?: string;
  max_fiat_amount?: string;
  fiat_currency?: string;
  settlement_asset: PaymentLinkSettlementAsset;
  reusable: boolean;
  expires_at?: string | null;
  slug?: string;
}

export interface UpdatePaymentLinkInput {
  title?: string;
  description?: string | null;
  is_active?: boolean;
  reusable?: boolean;
  expires_at?: string | null;
  fiat_amount?: string | null;
  min_fiat_amount?: string | null;
  max_fiat_amount?: string | null;
  settlement_asset?: PaymentLinkSettlementAsset;
}

export interface CreatePublicLinkSessionInput {
  fiat_amount?: string;
  buyer_refund_address?: string;
}

const LINK_ID_RE = /^[A-Za-z0-9_-]{3,64}$/;
const LINK_SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;
const FIAT_DECIMAL_RE = /^(0|[1-9][0-9]{0,6})(?:\.[0-9]{1,2})?$/;
const CONTROL_RE = /[\u0000-\u001f\u007f]/;

function ok<T>(value: T): Check<T> {
  return { ok: true, value };
}

function fail<T>(error: string): Check<T> {
  return { ok: false, error };
}

export function isValidLinkId(value: unknown): value is string {
  return typeof value === "string" && LINK_ID_RE.test(value);
}

/** Lowercases a payment link slug and returns it only if it matches the gateway slug format. */
export function normalizeLinkSlug(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const slug = value.trim().toLowerCase();
  return LINK_SLUG_RE.test(slug) ? slug : null;
}

export function isValidLinkSlug(value: unknown): value is string {
  return normalizeLinkSlug(value) !== null;
}

export function isPaymentLinkAsset(value: unknown): value is PaymentLinkSettlementAsset {
  return typeof value === "string" && (PAYMENT_LINK_ASSETS as readonly string[]).includes(value);
}

export function isPayDisplayState(value: unknown): value is PayDisplayState {
  return typeof value === "string" && (PAY_DISPLAY_STATES as readonly string[]).includes(value);
}

function parsePositiveFiat(raw: unknown, currency = "USD"): string | null {
  const code = currency.trim().toUpperCase();
  if (code === "JPY") {
    const s = typeof raw === "number" ? (Number.isInteger(raw) && raw > 0 ? String(raw) : "") : typeof raw === "string" ? raw.trim() : "";
    return /^[1-9][0-9]{0,8}$/.test(s) ? s : null;
  }
  if (typeof raw === "number") {
    if (!Number.isFinite(raw) || raw <= 0) return null;
    const formatted = raw.toFixed(2);
    return FIAT_DECIMAL_RE.test(formatted) && /[1-9]/.test(formatted) ? formatted : null;
  }
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!FIAT_DECIMAL_RE.test(trimmed) || !/[1-9]/.test(trimmed)) return null;
  const parts = trimmed.split(".");
  return parts[0] + "." + (parts[1] ?? "").padEnd(2, "0");
}

function fiatToCents(formatted: string): number {
  const [dollars = "0", cents = "00"] = formatted.split(".");
  return Number(dollars) * 100 + Number(cents.padEnd(2, "0").slice(0, 2));
}

function isValidIsoTimestamp(raw: unknown): raw is string {
  if (typeof raw !== "string") return false;
  const t = raw.trim();
  if (t.length < 10 || t.length > 40 || CONTROL_RE.test(t)) return false;
  return Number.isFinite(Date.parse(t));
}

const CREATE_LINK_KEYS = new Set([
  "title",
  "description",
  "amount_mode",
  "fiat_amount",
  "min_fiat_amount",
  "max_fiat_amount",
  "fiat_currency",
  "settlement_asset",
  "reusable",
  "expires_at",
  "slug",
]);

export function checkCreatePaymentLinkBody(body: unknown): Check<CreatePaymentLinkInput> {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return fail("Request body must be a JSON object.");
  }
  const b = body as Record<string, unknown>;
  const extra = Object.keys(b).filter((k) => !CREATE_LINK_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");

  if (typeof b.title !== "string" || CONTROL_RE.test(b.title)) {
    return fail("title: required text (1 to 120 characters).");
  }
  const title = b.title.trim();
  if (title.length < 1 || title.length > 120) {
    return fail("title: must be 1 to 120 characters.");
  }

  let description: string | undefined;
  if (b.description !== undefined && b.description !== null && b.description !== "") {
    if (typeof b.description !== "string" || b.description.length > 500 || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(b.description)) {
      return fail("description: up to 500 characters.");
    }
    description = b.description.trim();
  }

  const amountMode = b.amount_mode === undefined ? "fixed" : b.amount_mode;
  if (amountMode !== "fixed" && amountMode !== "custom") {
    return fail("amount_mode: must be fixed or custom.");
  }

  const asset = b.settlement_asset === undefined ? "KAS" : b.settlement_asset;
  if (!isPaymentLinkAsset(asset)) {
    return fail("settlement_asset: one of KAS, USDC, or USDT.");
  }

  const currencyRaw = b.fiat_currency === undefined || b.fiat_currency === "" ? "USD" : b.fiat_currency;
  if (!isSupportedFiatCurrency(currencyRaw)) {
    return fail("fiat_currency: must be one of " + SUPPORTED_FIAT_CURRENCIES.join(", ") + ".");
  }
  const fiatCurrency = normalizeFiatCurrency(currencyRaw);

  const reusable = b.reusable === undefined ? true : b.reusable;
  if (typeof reusable !== "boolean") {
    return fail("reusable: must be a boolean.");
  }

  const out: CreatePaymentLinkInput = {
    title,
    amount_mode: amountMode,
    fiat_currency: fiatCurrency,
    settlement_asset: asset,
    reusable,
  };
  if (description) out.description = description;

  if (amountMode === "fixed") {
    const amt = parsePositiveFiat(b.fiat_amount, fiatCurrency);
    if (!amt) return fail(fiatCurrency === "JPY" ? "fiat_amount: JPY amounts must be whole numbers." : "fiat_amount: required positive amount with up to 2 decimal places.");
    out.fiat_amount = amt;
  } else {
    if (b.min_fiat_amount !== undefined && b.min_fiat_amount !== null && b.min_fiat_amount !== "") {
      const minAmt = parsePositiveFiat(b.min_fiat_amount, fiatCurrency);
      if (!minAmt) return fail(fiatCurrency === "JPY" ? "min_fiat_amount: JPY amounts must be whole numbers." : "min_fiat_amount: positive amount with up to 2 decimal places.");
      out.min_fiat_amount = minAmt;
    }
    if (b.max_fiat_amount !== undefined && b.max_fiat_amount !== null && b.max_fiat_amount !== "") {
      const maxAmt = parsePositiveFiat(b.max_fiat_amount, fiatCurrency);
      if (!maxAmt) return fail(fiatCurrency === "JPY" ? "max_fiat_amount: JPY amounts must be whole numbers." : "max_fiat_amount: positive amount with up to 2 decimal places.");
      out.max_fiat_amount = maxAmt;
    }
    if (out.min_fiat_amount && out.max_fiat_amount && fiatToCents(out.min_fiat_amount) > fiatToCents(out.max_fiat_amount)) {
      return fail("min_fiat_amount must not exceed max_fiat_amount.");
    }
  }

  if (b.expires_at !== undefined && b.expires_at !== null && b.expires_at !== "") {
    if (!isValidIsoTimestamp(b.expires_at)) return fail("expires_at: must be a valid ISO timestamp.");
    out.expires_at = b.expires_at.trim();
  }

  if (b.slug !== undefined && b.slug !== null && b.slug !== "") {
    const normalizedSlug = normalizeLinkSlug(b.slug);
    if (!normalizedSlug) return fail("slug: 1 to 64 lowercase letters, numbers, or hyphens, not starting or ending with a hyphen.");
    out.slug = normalizedSlug;
  }

  return ok(out);
}

const UPDATE_LINK_KEYS = new Set([
  "title",
  "description",
  "is_active",
  "reusable",
  "expires_at",
  "fiat_amount",
  "min_fiat_amount",
  "max_fiat_amount",
  "settlement_asset",
]);

export function checkUpdatePaymentLinkBody(body: unknown): Check<UpdatePaymentLinkInput> {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return fail("Request body must be a JSON object.");
  }
  const b = body as Record<string, unknown>;
  const keys = Object.keys(b);
  if (keys.length === 0) return fail("Provide at least one field to update.");
  const extra = keys.filter((k) => !UPDATE_LINK_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");

  const out: UpdatePaymentLinkInput = {};

  if (b.title !== undefined) {
    if (typeof b.title !== "string" || CONTROL_RE.test(b.title) || b.title.trim().length < 1 || b.title.trim().length > 120) {
      return fail("title: must be 1 to 120 characters.");
    }
    out.title = b.title.trim();
  }

  if (b.description !== undefined) {
    if (b.description === null || b.description === "") {
      out.description = null;
    } else if (typeof b.description === "string" && b.description.length <= 500 && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(b.description)) {
      out.description = b.description.trim();
    } else {
      return fail("description: up to 500 characters.");
    }
  }

  if (b.is_active !== undefined) {
    if (typeof b.is_active !== "boolean") {
      return fail("is_active: must be a boolean.");
    }
    out.is_active = b.is_active;
  }

  if (b.reusable !== undefined) {
    if (typeof b.reusable !== "boolean") return fail("reusable: must be a boolean.");
    out.reusable = b.reusable;
  }

  if (b.settlement_asset !== undefined) {
    if (!isPaymentLinkAsset(b.settlement_asset)) return fail("settlement_asset: one of KAS, USDC, or USDT.");
    out.settlement_asset = b.settlement_asset;
  }

  if (b.expires_at !== undefined) {
    if (b.expires_at === null || b.expires_at === "") {
      out.expires_at = null;
    } else if (isValidIsoTimestamp(b.expires_at)) {
      out.expires_at = b.expires_at.trim();
    } else {
      return fail("expires_at: must be a valid ISO timestamp.");
    }
  }

  if (b.fiat_amount !== undefined) {
    if (b.fiat_amount === null || b.fiat_amount === "") {
      out.fiat_amount = null;
    } else {
      const amt = parsePositiveFiat(b.fiat_amount);
      if (!amt) return fail("fiat_amount: positive amount with up to 2 decimal places.");
      out.fiat_amount = amt;
    }
  }

  if (b.min_fiat_amount !== undefined) {
    if (b.min_fiat_amount === null || b.min_fiat_amount === "") {
      out.min_fiat_amount = null;
    } else {
      const amt = parsePositiveFiat(b.min_fiat_amount);
      if (!amt) return fail("min_fiat_amount: positive amount with up to 2 decimal places.");
      out.min_fiat_amount = amt;
    }
  }

  if (b.max_fiat_amount !== undefined) {
    if (b.max_fiat_amount === null || b.max_fiat_amount === "") {
      out.max_fiat_amount = null;
    } else {
      const amt = parsePositiveFiat(b.max_fiat_amount);
      if (!amt) return fail("max_fiat_amount: positive amount with up to 2 decimal places.");
      out.max_fiat_amount = amt;
    }
  }

  return ok(out);
}

const PUBLIC_SESSION_KEYS = new Set(["fiat_amount", "buyer_refund_address"]);

export function checkCreatePublicLinkSessionBody(body: unknown): Check<CreatePublicLinkSessionInput> {
  if (body === undefined || body === null) return ok({});
  if (typeof body !== "object" || Array.isArray(body)) {
    return fail("Request body must be a JSON object.");
  }
  const b = body as Record<string, unknown>;
  const extra = Object.keys(b).filter((k) => !PUBLIC_SESSION_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");

  const out: CreatePublicLinkSessionInput = {};
  if (b.fiat_amount !== undefined && b.fiat_amount !== null && b.fiat_amount !== "") {
    const amt = parsePositiveFiat(b.fiat_amount);
    if (!amt) return fail("fiat_amount: enter a positive amount with up to 2 decimal places.");
    out.fiat_amount = amt;
  }
  if (b.buyer_refund_address !== undefined && b.buyer_refund_address !== null && b.buyer_refund_address !== "") {
    if (typeof b.buyer_refund_address !== "string" || !isKaspaPayAddress(b.buyer_refund_address.trim())) {
      return fail("buyer_refund_address: enter a valid Kaspa address for this network.");
    }
    out.buyer_refund_address = b.buyer_refund_address.trim();
  }
  return ok(out);
}

/** Builds the canonical shareable payment link URL for the active deployment network. */
export function paymentLinkPublicUrl(slug: string, baseUrl: string = siteUrl()): string {
  return baseUrl.replace(/\/+$/, "") + "/pay/" + encodeURIComponent(slug);
}



/** Formats countdown seconds as MM:SS, clamped at 00:00. */
export function formatCountdown(seconds: number): string {
  const safe = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0));
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return String(mins).padStart(2, "0") + ":" + String(secs).padStart(2, "0");
}

/** Parses a positive integer sompi amount (number or digit string) into a bigint, or null when unusable. */
export function parseSompiSafe(raw: unknown): bigint | null {
  if (raw === null || raw === undefined || raw === "") return null;
  if (typeof raw === "number") {
    if (!Number.isSafeInteger(raw) || raw <= 0) return null;
    return BigInt(raw);
  }
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^[0-9]{1,18}$/.test(trimmed)) return null;
  const val = BigInt(trimmed);
  return val > 0n ? val : null;
}

function sumStablecoinOutputs(outputs: unknown): bigint | null {
  if (!Array.isArray(outputs) || outputs.length === 0) return null;
  let total = 0n;
  for (const item of outputs) {
    if (!item || typeof item !== "object") return null;
    const amount = parseSompiSafe((item as { amount_sompi?: unknown }).amount_sompi);
    if (amount === null) return null;
    total += amount;
  }
  return total > 0n ? total : null;
}

/**
 * Sompi the buyer must send for a checkout session, read from the gateway session payload:
 * quoted_sompi (KAS and stablecoin sessions both carry it), else stablecoin_settlement.total_buyer_sompi,
 * else the sum of stablecoin_settlement.outputs (swap deposit + protocol fee). Null when none is usable.
 */
export function sessionRequiredSompi(session: PaySessionV2 | null | undefined): bigint | null {
  if (!session) return null;
  const quoted = parseSompiSafe(session.quoted_sompi);
  if (quoted !== null) return quoted;
  const stableTotal = parseSompiSafe(session.stablecoin_settlement?.total_buyer_sompi);
  if (stableTotal !== null) return stableTotal;
  return sumStablecoinOutputs(session.stablecoin_settlement?.outputs);
}

/**
 * Merges a polled or refreshed session over the previous one. A response that omits the locked quote
 * (or the stablecoin block / USD amount) keeps the previous values; a response that carries a new
 * quoted_sompi (for example after a quote refresh) always replaces the old one.
 */
export function mergeSession(prev: PaySessionV2 | null, next: PaySessionV2): PaySessionV2 {
  if (!prev || prev.session_id !== next.session_id) return next;
  const merged: PaySessionV2 = { ...prev, ...next };
  if ((next.quoted_sompi === undefined || next.quoted_sompi === null) && prev.quoted_sompi != null) {
    merged.quoted_sompi = prev.quoted_sompi;
  }
  if ((next.stablecoin_settlement === undefined || next.stablecoin_settlement === null) && prev.stablecoin_settlement) {
    merged.stablecoin_settlement = prev.stablecoin_settlement;
  }
  if ((next.amount_usd === undefined || next.amount_usd === null || next.amount_usd === "") && prev.amount_usd != null) {
    merged.amount_usd = prev.amount_usd;
  }
  // A poll that omits receipt keeps a receipt already attached; an explicit null (signing off) is kept as null.
  if (next.receipt === undefined && prev.receipt !== undefined) {
    merged.receipt = prev.receipt;
  }
  return merged;
}

const RECEIPT_TXID_RE = /^[0-9a-fA-F]{64}$/;

/**
 * True only when the gateway attached a signed receipt to the session: a non-empty object, or a non-empty
 * (trimmed) string. null, undefined, {}, "" and arrays are treated as no receipt.
 */
export function hasSignedReceipt(session: Pick<PaySessionV2, "receipt"> | null | undefined): boolean {
  const receipt = session?.receipt;
  if (receipt === null || receipt === undefined) return false;
  if (typeof receipt === "string") return receipt.trim().length > 0;
  if (typeof receipt === "object" && !Array.isArray(receipt)) return Object.keys(receipt).length > 0;
  return false;
}

/**
 * Gateway path of the stored signed receipt, /v1/receipts/<txid>, or null when the session has no signed
 * receipt or no 64-hex transaction id. Callers prefix the public gateway URL. The transaction id falls back
 * to kas_tx_id, matching the confirmed transaction id shown in checkout and POS.
 */
export function sessionSignedReceiptHref(
  session: (Pick<PaySessionV2, "receipt" | "txid"> & { kas_tx_id?: string | null }) | null | undefined,
): string | null {
  if (!session || !hasSignedReceipt(session)) return null;
  const raw = session.txid ?? session.kas_tx_id ?? null;
  if (typeof raw !== "string") return null;
  const txid = raw.trim();
  if (!RECEIPT_TXID_RE.test(txid)) return null;
  return "/v1/receipts/" + encodeURIComponent(txid.toLowerCase());
}

/** Timestamp the buyer-facing countdown runs to: the session expiry first, then the rate-lock expiry. */
export function sessionCountdownExpiry(session: PaySessionV2 | null | undefined): string | null {
  if (!session) return null;
  return session.expires_at ?? session.rate_expires_at ?? session.stablecoin_settlement?.quote_expires_at ?? null;
}

export type LinkSessionConflict = "completed" | "session_open" | null;

/**
 * Classifies a 409 from POST public link sessions. The gateway answers pay_link_completed once a single-use
 * link is paid and pay_link_session_open while an earlier checkout for it is still live; the two must not be
 * conflated. stablecoin_payout_address_unavailable and unknown conflicts return null (shown as an error).
 */
export function classifyLinkSessionConflict(status: number, code: unknown, message?: unknown): LinkSessionConflict {
  if (status !== 409) return null;
  const c = typeof code === "string" ? code.trim().toLowerCase() : "";
  if (c === "pay_link_completed") return "completed";
  if (c === "pay_link_session_open") return "session_open";
  if (c !== "") return null;
  const m = typeof message === "string" ? message.toLowerCase() : "";
  if (m.includes("already open") || m.includes("in progress")) return "session_open";
  if (m.includes("already been paid") || m.includes("already paid")) return "completed";
  return null;
}

/** Resolves the buyer-facing plain-language display state from a gateway session payload. */
export function resolveDisplayState(session: PaySessionV2, nowMs: number = Date.now()): PayDisplayState {
  if (isPayDisplayState(session.display_state)) {
    if (session.display_state === "ready_to_pay") {
      const exp = session.expires_at ?? session.rate_locked_until;
      if (exp && Number.isFinite(Date.parse(exp)) && Date.parse(exp) <= nowMs) {
        return "quote_expired";
      }
    }
    return session.display_state;
  }

  const raw = typeof session.status === "string" ? session.status.toLowerCase() : "";
  if (raw === "confirmed" || raw === "settled" || raw === "completed" || raw === "reconciled") return "confirmed";
  if (raw === "detected" || raw === "payment_detected" || raw === "confirming" || raw === "seen") return "payment_detected";
  if (raw === "underpaid") return "underpaid";
  if (raw === "expired" || raw === "quote_expired") return "quote_expired";

  if (session.underpaid_sompi !== undefined && session.underpaid_sompi !== null && String(session.underpaid_sompi) !== "0" && String(session.underpaid_sompi) !== "") {
    return "underpaid";
  }

  const exp = session.expires_at ?? session.rate_locked_until;
  if (exp && Number.isFinite(Date.parse(exp)) && Date.parse(exp) <= nowMs) {
    return "quote_expired";
  }

  return "ready_to_pay";
}
