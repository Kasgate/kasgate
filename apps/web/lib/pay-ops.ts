/**
 * KasGate Pay merchant operations (testnet-10 only): types and strict validators shared by the /api/pay/orders/*,
 * /api/pay/export proxy routes and the dashboard Pay Operations panel. Refunds are non-custodial: the gateway returns a
 * pre-filled payout URI and memo, the merchant sends from their own wallet, then confirms the payout tx hash.
 */
import {
  isEvmAddress,
  isKaspaPayAddress,
  kaspaPayPrefix,
  isValidOrderRef,
  isValidSessionId,
  RECONCILIATION_STATUSES,
  type Check,
  type PayItemizedReceipt,
  type PayLineItem,
  type ReconciliationStatus,
} from "./kasgate-pay";

export { RECONCILIATION_STATUSES, type ReconciliationStatus };

export const REFUND_ASSETS = ["KAS", "USDC", "USDT"] as const;
export type RefundAsset = (typeof REFUND_ASSETS)[number];
export const MAX_REFUND_REASON_CHARS = 300;
export const ORDERS_DEFAULT_LIMIT = 50;
export const ORDERS_MAX_LIMIT = 200;
export const EXPORT_FORMATS = ["csv", "json"] as const;
export type ExportFormat = (typeof EXPORT_FORMATS)[number];
export const EXPORT_ASSETS = ["ALL", "KAS", "USDC", "USDT"] as const;
export type ExportAsset = (typeof EXPORT_ASSETS)[number];

/** A refund attached to an order (GET /v1/pay/orders/{session_id} refunds[]). */
export interface PayRefund {
  refund_id: string;
  status: "awaiting_payout" | "completed" | string;
  asset?: RefundAsset | string;
  refund_kas?: string | null;
  refund_usd?: string | null;
  recipient_address?: string | null;
  payout_uri?: string | null;
  memo?: string | null;
  reason?: string | null;
  tx_hash?: string | null;
  settlement_mode?: "l1" | "tn10_sandbox" | string | null;
  chain?: string | null;
  created_at?: string | null;
  completed_at?: string | null;
  refund_receipt?: Record<string, unknown> | null;
  /** Stored when the refund completed; absent on older refunds. */
  refund_kas_usd_rate?: string | number | null;
  refund_usd_value?: string | number | null;
  kas_filing_rate_at_refund?: string | number | null;
  [key: string]: unknown;
}

/** One order row (GET /v1/pay/orders) and the full order (GET /v1/pay/orders/{session_id}). */
export interface PayOrder {
  session_id: string;
  status?: string;
  reconciliation_status: ReconciliationStatus | string;
  merchant_id?: string;
  order_id?: string | null;
  invoice_id?: string | null;
  item_name?: string | null;
  amount_usd?: string;
  fiat_currency?: string | null;
  fiat_amount?: string | number | null;
  usd_fiat_rate?: string | number | null;
  filing_currency?: string | null;
  kas_filing_rate_at_sale?: string | number | null;
  gross_sompi?: string | number | null;
  kas_amount?: string | null;
  demo?: boolean;
  kas_usd_rate?: string | null;
  platform_fee_kas?: string | null;
  net_settlement_kas?: string | null;
  settlement_asset?: string;
  settlement_chain?: string;
  settlement_address?: string;
  kas_tx_id?: string | null;
  settlement_tx_hash?: string | null;
  settlement_mode?: "l1" | "tn10_sandbox" | string | null;
  payer_address?: string | null;
  customer_refund_address?: string | null;
  receipt_id?: string | null;
  line_items?: PayLineItem[] | null;
  itemized_receipt?: PayItemizedReceipt | null;
  refunds?: PayRefund[];
  /** Overall refund status from the gateway. Returned by the public receipt; not yet by the merchant order endpoint. */
  refund_status?: "none" | "partial" | "full" | string | null;
  refunded_usd?: string | null;
  refunded_kas?: string | null;
  created_at?: string | null;
  settled_at?: string | null;
  [key: string]: unknown;
}

export interface PayOrdersSummary {
  order_count?: number;
  gross_usd?: string;
  gross_kas?: string;
  platform_fee_kas?: string;
  net_settlement_kas?: string;
  refunded_usd?: string;
  by_reconciliation_status?: Partial<Record<ReconciliationStatus, number>>;
  [key: string]: unknown;
}

export interface PayOrdersPage {
  orders: PayOrder[];
  total: number;
  summary: PayOrdersSummary;
}

/** POST /v1/pay/orders/{session_id}/refunds body. Omitting both amounts refunds the full order. */
export interface CreatePayRefundRequest {
  asset: RefundAsset;
  amount_kas?: string;
  amount_usd?: string;
  recipient_address?: string;
  reason?: string;
  chain?: "kaspa" | "base" | "bnb";
}

export interface CreatePayRefundResponse extends PayRefund {
  status: "awaiting_payout" | string;
  payout_uri: string;
  memo: string;
  refund_kas: string | null;
  refund_usd: string | null;
  recipient_address: string;
}

/** POST /v1/pay/orders/{session_id}/refunds/{refund_id}/confirm body: exactly one of the two. */
export type ConfirmPayRefundRequest = { tx_hash: string } | { sandbox_simulate: true };

function ok<T>(value: T): Check<T> {
  return { ok: true, value };
}
function fail<T>(error: string): Check<T> {
  return { ok: false, error };
}

const REFUND_ID_RE = /^rfd_[0-9a-f]{32}$/;
const KAS_AMOUNT_RE = /^(0|[1-9][0-9]{0,11})(\.[0-9]{1,8})?$/;
const USD_AMOUNT_RE = /^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$/;
const CONTROL_RE = /[\u0000-\u001f\u007f]/;
const TS_RE = /^(?:[0-9]{1,12}|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2}))?)$/;
const TX_HASH_RE = /^[0-9a-fA-F]{64}$/;
const REFUND_KEYS = new Set(["amount_kas", "amount_usd", "asset", "chain", "recipient_address", "reason"]);
const REFUND_CHAINS = ["kaspa", "base", "bnb"] as const;

export function isReconciliationStatus(value: unknown): value is ReconciliationStatus {
  return typeof value === "string" && (RECONCILIATION_STATUSES as readonly string[]).includes(value);
}

export function isRefundAsset(value: unknown): value is RefundAsset {
  return typeof value === "string" && (REFUND_ASSETS as readonly string[]).includes(value);
}

export function isValidRefundId(value: unknown): value is string {
  return typeof value === "string" && REFUND_ID_RE.test(value);
}

/** from_ts / to_ts accepted by this proxy: unix seconds, a YYYY-MM-DD date or an ISO 8601 timestamp (normalised to ISO before forwarding). */
export function isValidTimestampParam(value: unknown): value is string {
  if (typeof value !== "string" || !TS_RE.test(value)) return false;
  if (/^[0-9]+$/.test(value)) return true;
  if (!Number.isFinite(Date.parse(value))) return false;
  // Reject calendar rollovers such as 2026-02-31 (Date.parse would silently move them to March).
  const [y, m, d] = value.slice(0, 10).split("-").map(Number) as [number, number, number];
  const probe = new Date(Date.UTC(y, m - 1, d));
  return probe.getUTCFullYear() === y && probe.getUTCMonth() === m - 1 && probe.getUTCDate() === d;
}

/** Recipient address format for a refund asset (gateway validation): a Kaspa address of the Pay network (kaspa: / kaspatest:) for KAS; an EVM 0x address for USDC / USDT. */
export function isRefundRecipient(asset: RefundAsset, value: unknown): value is string {
  if (typeof value !== "string" || value === "" || value.length > 100 || value !== value.trim()) return false;
  if (asset === "KAS") return isKaspaPayAddress(value);
  return isEvmAddress(value);
}

/** A KAS refund payout tx hash: a 64-hex Kaspa transaction id. */
export function isValidPayoutTxHash(value: unknown): value is string {
  return typeof value === "string" && TX_HASH_RE.test(value);
}

function positive(text: string): boolean {
  return /[1-9]/.test(text);
}

export function checkRefundRequest(body: unknown): Check<CreatePayRefundRequest> {
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail("Request body must be a JSON object.");
  const b = body as Record<string, unknown>;
  const extra = Object.keys(b).filter((k) => !REFUND_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");
  if (!isRefundAsset(b.asset)) return fail("asset: one of KAS, USDC or USDT.");
  const out: CreatePayRefundRequest = { asset: b.asset };
  if (b.chain !== undefined && b.chain !== null && b.chain !== "") {
    if (typeof b.chain !== "string" || !(REFUND_CHAINS as readonly string[]).includes(b.chain)) return fail("chain: kaspa, base or bnb.");
    if (b.asset === "KAS" && b.chain !== "kaspa") return fail("chain: KAS refunds are paid on kaspa.");
    if (b.asset !== "KAS" && b.chain === "kaspa") return fail("chain: stablecoin refunds are paid on base or bnb.");
    out.chain = b.chain as CreatePayRefundRequest["chain"];
  }
  const hasKas = b.amount_kas !== undefined && b.amount_kas !== null && b.amount_kas !== "";
  const hasUsd = b.amount_usd !== undefined && b.amount_usd !== null && b.amount_usd !== "";
  if (hasKas && hasUsd) return fail("Send amount_kas or amount_usd, not both (omit both for a full refund).");
  if (hasKas) {
    if (typeof b.amount_kas !== "string" || !KAS_AMOUNT_RE.test(b.amount_kas) || !positive(b.amount_kas)) return fail("amount_kas: a positive KAS amount with at most 8 decimals.");
    out.amount_kas = b.amount_kas;
  }
  if (hasUsd) {
    if (typeof b.amount_usd !== "string" || !USD_AMOUNT_RE.test(b.amount_usd) || !positive(b.amount_usd)) return fail("amount_usd: a positive USD amount with at most 2 decimals (max $99,999.99).");
    out.amount_usd = b.amount_usd;
  }
  if (b.recipient_address !== undefined && b.recipient_address !== null && b.recipient_address !== "") {
    if (!isRefundRecipient(b.asset, b.recipient_address)) {
      return fail(b.asset === "KAS" ? "recipient_address: a " + kaspaPayPrefix() + " address with a valid checksum." : "recipient_address: an EVM 0x address for " + b.asset + " on base or bnb.");
    }
    out.recipient_address = b.recipient_address;
  }
  if (b.reason !== undefined && b.reason !== null && b.reason !== "") {
    if (typeof b.reason !== "string" || b.reason.length > MAX_REFUND_REASON_CHARS || CONTROL_RE.test(b.reason)) return fail("reason: up to " + MAX_REFUND_REASON_CHARS + " printable characters.");
    out.reason = b.reason.trim();
  }
  return ok(out);
}

export function checkRefundConfirmRequest(body: unknown): Check<ConfirmPayRefundRequest> {
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail("Request body must be a JSON object.");
  const b = body as Record<string, unknown>;
  const keys = Object.keys(b);
  if (keys.length === 1 && b.sandbox_simulate === true) return ok({ sandbox_simulate: true });
  if (keys.length === 1 && isValidPayoutTxHash(b.tx_hash)) return ok({ tx_hash: b.tx_hash });
  return fail("Send exactly one of a 64-hex KAS payout tx_hash or sandbox_simulate: true (TN10 sandbox / demo orders).");
}

export type QueryRecord = Record<string, string>;

function intParam(value: string | null, fallback: number, min: number, max: number): number | null {
  if (value === null || value === "") return fallback;
  if (!/^\d{1,7}$/.test(value)) return null;
  const n = Number(value);
  return n >= min && n <= max ? n : null;
}

/** Gateway from_ts / to_ts are ISO-8601: unix seconds and YYYY-MM-DD are converted, ISO values pass through. */
export function toIsoTimestamp(value: string, endOfDay = false): string {
  if (/^[0-9]+$/.test(value)) return new Date(Number(value) * 1000).toISOString().replace(/\.000Z$/, "Z");
  if (/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value)) return value + (endOfDay ? "T23:59:59Z" : "T00:00:00Z");
  return value;
}

function tsMillis(value: string): number {
  return Date.parse(toIsoTimestamp(value));
}

function checkRange(params: URLSearchParams, out: QueryRecord): string | null {
  for (const key of ["from_ts", "to_ts"] as const) {
    const value = params.get(key);
    if (value === null || value === "") continue;
    if (!isValidTimestampParam(value)) return key + ": unix seconds, YYYY-MM-DD or an ISO 8601 timestamp.";
    out[key] = toIsoTimestamp(value, key === "to_ts");
  }
  const from = out.from_ts;
  const to = out.to_ts;
  if (from && to && Date.parse(from) > Date.parse(to)) return "from_ts must not be after to_ts.";
  return null;
}

/** GET /api/pay/orders query -> the whitelisted gateway query (status, order_id, from_ts, to_ts, limit, offset). */
export function checkOrdersQuery(params: URLSearchParams): Check<QueryRecord> {
  const out: QueryRecord = {};
  const status = params.get("status");
  if (status !== null && status !== "") {
    if (!isReconciliationStatus(status)) return fail("status: one of " + RECONCILIATION_STATUSES.join(", ") + ".");
    out.status = status;
  }
  const orderId = params.get("order_id");
  if (orderId !== null && orderId !== "") {
    if (!isValidOrderRef(orderId)) return fail("order_id: 1-128 characters of A-Z, a-z, 0-9, _ . : # / -.");
    out.order_id = orderId;
  }
  const rangeError = checkRange(params, out);
  if (rangeError) return fail(rangeError);
  const limit = intParam(params.get("limit"), ORDERS_DEFAULT_LIMIT, 1, ORDERS_MAX_LIMIT);
  const offset = intParam(params.get("offset"), 0, 0, 1_000_000);
  if (limit === null || offset === null) return fail("limit must be 1-" + ORDERS_MAX_LIMIT + " and offset a non-negative integer.");
  out.limit = String(limit);
  out.offset = String(offset);
  return ok(out);
}

/** GET /api/pay/export query -> {format, gateway path, query}. */
export function checkExportQuery(params: URLSearchParams): Check<{ format: ExportFormat; path: string; query: QueryRecord }> {
  const format = params.get("format") ?? "csv";
  if (format !== "csv" && format !== "json") return fail("format: csv or json.");
  const query: QueryRecord = {};
  const status = params.get("status");
  if (status !== null && status !== "") {
    if (!isReconciliationStatus(status)) return fail("status: one of " + RECONCILIATION_STATUSES.join(", ") + ".");
    query.status = status;
  }
  const orderId = params.get("order_id");
  if (orderId !== null && orderId !== "") {
    if (!isValidOrderRef(orderId)) return fail("order_id: 1-128 characters of A-Z, a-z, 0-9, _ . : # / -.");
    query.order_id = orderId;
  }
  const assetRaw = params.get("asset");
  if (assetRaw !== null && assetRaw !== "") {
    const asset = assetRaw.trim().toUpperCase();
    if (!(EXPORT_ASSETS as readonly string[]).includes(asset)) {
      return fail("asset: one of " + EXPORT_ASSETS.join(", ") + ".");
    }
    query.asset = asset;
  }
  for (const key of ["from", "to"] as const) {
    const value = params.get(key);
    if (value === null || value === "") continue;
    if (!isValidTimestampParam(value)) return fail(key + ": unix seconds, YYYY-MM-DD or an ISO 8601 timestamp.");
    query[key] = toIsoTimestamp(value, key === "to");
  }
  if (query.from && query.to && Date.parse(query.from) > Date.parse(query.to)) {
    return fail("from must not be after to.");
  }
  const rangeError = checkRange(params, query);
  if (rangeError) return fail(rangeError);
  return ok({ format, path: format === "csv" ? "/v1/pay/export.csv" : "/v1/pay/export.json", query });
}

/** Download file name for an export, e.g. kasgate-pay-orders_2026-12-01_2026-12-11.csv. */
export function exportFileName(format: ExportFormat, query: QueryRecord, now: Date = new Date()): string {
  const label = (v: string | undefined) => {
    if (!v) return "";
    const d = new Date(tsMillis(v));
    return Number.isNaN(d.getTime()) ? "" : d.toISOString().slice(0, 10);
  };
  const from = label(query.from ?? query.from_ts);
  const to = label(query.to ?? query.to_ts);
  const range = from || to ? (from || "start") + "_" + (to || "now") : "all_" + now.toISOString().slice(0, 10);
  const status = query.status ? "_" + query.status : "";
  const asset = query.asset && query.asset !== "ALL" ? "_" + query.asset.toLowerCase() : "";
  return "kasgate-pay-orders_" + range + status + asset + "." + format;
}

export function sessionPath(sessionId: string): string {
  if (!isValidSessionId(sessionId)) throw new Error("invalid session id");
  return "/v1/pay/orders/" + encodeURIComponent(sessionId);
}

/** Index of a reconciliation status on the pending -> kas_confirmed -> stablecoin_settled -> reconciled track (-1 when unknown). */
export function reconciliationStep(status: unknown): number {
  return isReconciliationStatus(status) ? RECONCILIATION_STATUSES.indexOf(status) : -1;
}

/** Orders can be refunded once settled (gateway: 409 order_not_settled otherwise). */
export function isRefundable(order: Pick<PayOrder, "status" | "reconciliation_status">): boolean {
  if (typeof order.status === "string") return order.status === "settled";
  return reconciliationStep(order.reconciliation_status) >= 1;
}

/** The itemized receipt is shown only for settled orders (or once an L1 kas_tx_id exists); never for pending orders. */
export function hasItemizedReceipt(order: Pick<PayOrder, "status" | "kas_tx_id">): boolean {
  return order.status === "settled" || (typeof order.kas_tx_id === "string" && order.kas_tx_id !== "");
}

/**
 * Only render payout URIs on the gateway's schemes (pay_ops._payout_uri): kaspatest:<addr>?... for KAS and
 * usdc:<base|bnb>:0x... / usdt:<base|bnb>:0x... for stablecoins. Anything else is shown as nothing.
 */
export function safePayoutUri(value: unknown): string | null {
  if (typeof value !== "string" || value.length > 512 || /[\s\u0000-\u001f\u007f<>"'`\\]/.test(value)) return null;
  if (value.startsWith(kaspaPayPrefix()) && /^kaspa(?:test)?:[a-z0-9]+(?:\?.*)?$/.test(value)) return value;
  if (/^(?:usdc|usdt):(?:base|bnb):0x[0-9a-fA-F]{40}(?:\?.*)?$/.test(value)) return value;
  return null;
}

/** ISO-8601 UTC timestamp for the start (or end) of a YYYY-MM-DD UTC day; null when the date is not valid. */
export function dayToIso(day: string, endOfDay = false): string | null {
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(day)) return null;
  const t = Date.parse(day + "T00:00:00Z");
  if (!Number.isFinite(t)) return null;
  return toIsoTimestamp(day, endOfDay);
}
