/**
 * Client-side tax / accounting export: RFC 4180 CSV (CRLF, quoted fields) with spreadsheet formula-injection
 * neutralisation, plus a JSON export of the same rows. Pure functions; the download itself is done by the caller.
 */
import type { PayOrder } from "./pay-ops";
import type { SettlementRead } from "./types";

/** Leading characters a spreadsheet may treat as a formula or control sequence (OWASP CSV injection). */
export const FORMULA_PREFIXES: readonly string[] = ["=", "+", "-", "@", "\t", "\r"];

/** Formula triggers, including "|", a leading line feed or NUL, and the full-width forms of = + - @ |. */
const FORMULA_TRIGGERS: ReadonlySet<string> = new Set(["=", "+", "-", "@", "|", "\n", "\u0000", "\uFF1D", "\uFF0B", "\uFF0D", "\uFF20", "\uFF5C"]);

/** Whitespace, control characters and invisible marks a spreadsheet may skip before reading a formula. */
function isIgnorableLead(ch: string): boolean {
  const code = ch.charCodeAt(0);
  return (
    code <= 0x20 ||
    (code >= 0x7f && code <= 0x9f) ||
    code === 0x00a0 ||
    code === 0x1680 ||
    (code >= 0x2000 && code <= 0x200f) ||
    code === 0x2028 ||
    code === 0x2029 ||
    code === 0x202f ||
    code === 0x205f ||
    code === 0x3000 ||
    code === 0xfeff
  );
}

export type ExportValue = string | number | bigint | boolean | null | undefined;
export type ExportRow = Record<string, ExportValue>;

/**
 * Prefixes a single quote to text a spreadsheet could evaluate as a formula: text starting with a formula character,
 * a tab, CR, LF or NUL, or with whitespace / control characters / a BOM followed by a formula character.
 */
export function neutralizeFormula(text: string): string {
  if (text.length === 0) return text;
  if (FORMULA_PREFIXES.includes(text[0]!) || text[0] === "\n" || text[0] === "\u0000") return "'" + text;
  let i = 0;
  while (i < text.length && isIgnorableLead(text[i]!)) i++;
  return i < text.length && FORMULA_TRIGGERS.has(text[i]!) ? "'" + text : text;
}

/** One CSV field: neutralised text, quoted (with doubled quotes) when it holds a comma, quote, CR or LF. */
export function csvField(value: ExportValue): string {
  if (value === null || value === undefined) return "";
  // Numbers and bigints are emitted as numbers (a negative number is data, not a formula).
  const text = typeof value === "number" || typeof value === "bigint" ? String(value) : neutralizeFormula(String(value));
  return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
}

/** RFC 4180 CSV: header row, CRLF line endings, trailing CRLF. */
export function toCsv(columns: readonly string[], rows: readonly ExportRow[]): string {
  const lines = [columns.map((c) => csvField(c)).join(",")];
  for (const row of rows) lines.push(columns.map((c) => csvField(row[c])).join(","));
  return lines.join("\r\n") + "\r\n";
}

/** Pretty JSON with bigints as decimal strings. */
export function toJsonExport(kind: string, columns: readonly string[], rows: readonly ExportRow[], exportedAt: Date = new Date()): string {
  const clean = rows.map((row) => {
    const out: Record<string, string | number | boolean | null> = {};
    for (const c of columns) {
      const v = row[c];
      out[c] = v === undefined ? null : typeof v === "bigint" ? v.toString() : v;
    }
    return out;
  });
  return JSON.stringify({ kind, exported_at: exportedAt.toISOString(), count: clean.length, rows: clean }, null, 2) + "\n";
}

export const SETTLEMENT_EXPORT_COLUMNS = [
  "settled_at_utc",
  "created_at_utc",
  "tx_id",
  "network",
  "endpoint_slug",
  "payment_scheme",
  "status",
  "payer_address",
  "merchant_address",
  "gross_sompi",
  "merchant_amount_sompi",
  "platform_fee_sompi",
  "kas_usd_rate",
  "usd_value_at_settlement",
  "request_method",
  "request_path",
] as const;

export function settlementExportRows(rows: readonly SettlementRead[], slugById: ReadonlyMap<string, string>): ExportRow[] {
  return rows.map((r) => ({
    settled_at_utc: r.settled_at ?? null,
    created_at_utc: r.created_at,
    tx_id: r.tx_id,
    network: r.network,
    endpoint_slug: slugById.get(r.endpoint_id) ?? r.endpoint_id,
    payment_scheme: r.payment_scheme,
    status: r.status,
    payer_address: r.payer_address,
    merchant_address: r.merchant_address,
    gross_sompi: String(r.amount_sompi),
    merchant_amount_sompi: String(r.merchant_amount_sompi),
    platform_fee_sompi: String(r.fee_amount_sompi),
    kas_usd_rate: r.kas_usd_rate,
    usd_value_at_settlement: r.usd_value_at_settlement,
    request_method: r.request_method,
    request_path: r.request_path,
  }));
}

export const PAY_ORDER_EXPORT_COLUMNS = [
  "settled_at_utc",
  "created_at_utc",
  "session_id",
  "order_id",
  "invoice_id",
  "item_name",
  "status",
  "reconciliation_status",
  "amount_usd",
  "kas_amount",
  "kas_usd_rate",
  "platform_fee_kas",
  "net_settlement_kas",
  "settlement_asset",
  "settlement_chain",
  "kas_tx_id",
  "settlement_tx_hash",
  "receipt_id",
  "refunded_usd",
  "refunded_kas",
] as const;

function str(v: unknown): string | null {
  return typeof v === "string" ? v : typeof v === "number" && Number.isFinite(v) ? String(v) : null;
}

export function payOrderExportRows(orders: readonly PayOrder[]): ExportRow[] {
  return orders.map((o) => ({
    settled_at_utc: str(o.settled_at),
    created_at_utc: str(o.created_at),
    session_id: o.session_id,
    order_id: str(o.order_id),
    invoice_id: str(o.invoice_id),
    item_name: str(o.item_name),
    status: str(o.status),
    reconciliation_status: str(o.reconciliation_status),
    amount_usd: str(o.amount_usd),
    kas_amount: str(o.kas_amount),
    kas_usd_rate: str(o.kas_usd_rate),
    platform_fee_kas: str(o.platform_fee_kas),
    net_settlement_kas: str(o.net_settlement_kas),
    settlement_asset: str(o.settlement_asset),
    settlement_chain: str(o.settlement_chain),
    kas_tx_id: str(o.kas_tx_id),
    settlement_tx_hash: str(o.settlement_tx_hash),
    receipt_id: str(o.receipt_id),
    refunded_usd: str(o.refunded_usd),
    refunded_kas: str(o.refunded_kas),
  }));
}

/** "kasgate-settlements-2026-12-17.csv" style file name (UTC date). */
export function exportFileName(kind: string, ext: "csv" | "json", now: Date = new Date()): string {
  return "kasgate-" + kind + "-" + now.toISOString().slice(0, 10) + "." + ext;
}
