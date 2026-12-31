/**
 * Client-side tax / accounting export: RFC 4180 CSV (CRLF, quoted fields) with spreadsheet formula-injection
 * neutralisation, plus a JSON export of the same rows. Pure functions; the download itself is done by the caller.
 */
import { USD_MICROS_PER_DOLLAR } from "./config";
import { exactKasToSompi, parseSompi, plainExactKas } from "./exact-kas";
import type { PayOrder, PayRefund } from "./pay-ops";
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

/** Appended columns only: every original column keeps its position. */
export const PAY_ORDER_REFUND_EXPORT_COLUMNS = [
  ...PAY_ORDER_EXPORT_COLUMNS,
  "row_type",
  "refund_id",
  "refund_txid",
  "refund_kas",
  "refund_date_utc",
  "refund_asset",
  "refund_asset_amount",
  "refund_kas_usd_rate",
  "refund_usd_value",
  "filing_currency",
  "kas_filing_rate_at_sale",
  "kas_filing_rate_at_refund",
] as const;

/** Stablecoin refunds use the order's USD amount, one stablecoin unit per USD. */
function stablecoinAmount(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const match = /^(\d+)(?:\.(\d*))?(?:[eE]([+-]?\d{1,3}))?$/.exec(value.trim());
  if (!match) return null;
  const fraction = match[2] ?? "";
  const decimals = (USD_MICROS_PER_DOLLAR - 1n).toString().length;
  const exponent = Number(match[3] ?? "0") - fraction.length + decimals;
  let units = BigInt(match[1]! + fraction);
  if (exponent >= 0) {
    units *= 10n ** BigInt(exponent);
  } else {
    const divisor = 10n ** BigInt(-exponent);
    if (units % divisor !== 0n) return null;
    units /= divisor;
  }
  return (units / USD_MICROS_PER_DOLLAR).toString() + "." + (units % USD_MICROS_PER_DOLLAR).toString().padStart(decimals, "0");
}

function refundAssetAmount(refund: PayRefund, order: PayOrder, sompi: bigint): { asset: string; amount: string } {
  const own = str(refund.asset)?.trim();
  const asset = (own || str(order.settlement_asset) || "").split(":")[0]!.toUpperCase();
  let amount: string | null = null;
  if (asset === "KAS") amount = plainExactKas(sompi);
  else if (asset === "USDC" || asset === "USDT") amount = stablecoinAmount(refund.refund_usd);
  if (amount === null) throw new Error("A refund amount could not be read. Try exporting again.");
  return { asset, amount };
}

/** Each order row followed by one row per completed refund. Pending refunds have not moved funds yet. */
export function payOrderExportRowsWithRefunds(orders: readonly PayOrder[]): ExportRow[] {
  const rows: ExportRow[] = [];
  const orderRows = payOrderExportRows(orders);
  orders.forEach((order, index) => {
    rows.push({
      ...orderRows[index]!,
      row_type: "order",
      refund_id: null,
      refund_txid: null,
      refund_kas: null,
      refund_date_utc: null,
      refund_asset: null,
      refund_asset_amount: null,
      refund_kas_usd_rate: null,
      refund_usd_value: null,
      filing_currency: str(order.filing_currency),
      kas_filing_rate_at_sale: str(order.kas_filing_rate_at_sale),
      kas_filing_rate_at_refund: null,
    });
    for (const refund of Array.isArray(order.refunds) ? order.refunds : []) {
      if (!refund || refund.status !== "completed") continue;
      const sompi = parseSompi(refund.refund_sompi) ?? exactKasToSompi(str(refund.refund_kas));
      if (sompi === null) throw new Error("A refund amount could not be read. Try exporting again.");
      const row: ExportRow = {};
      for (const column of PAY_ORDER_REFUND_EXPORT_COLUMNS) row[column] = null;
      const date = str(refund.completed_at);
      const refundedAsset = refundAssetAmount(refund, order, sompi);
      const [refundRate, refundUsd] = refundRateValues(refund.refund_kas_usd_rate, refund.refund_usd_value);
      rows.push({
        ...row,
        settled_at_utc: date,
        created_at_utc: str(refund.created_at),
        session_id: order.session_id,
        order_id: str(order.order_id),
        invoice_id: str(order.invoice_id),
        kas_usd_rate: str(order.kas_usd_rate),
        settlement_asset: str(refund.asset),
        kas_tx_id: refund.asset === "KAS" ? str(refund.tx_hash) : null,
        receipt_id: str(order.receipt_id),
        row_type: "refund",
        refund_id: str(refund.refund_id),
        refund_txid: str(refund.tx_hash),
        refund_kas: plainExactKas(sompi),
        refund_date_utc: date,
        refund_asset: refundedAsset.asset,
        refund_asset_amount: refundedAsset.amount,
        refund_kas_usd_rate: refundRate,
        refund_usd_value: refundUsd,
        filing_currency: str(order.filing_currency),
        kas_filing_rate_at_sale: null,
        kas_filing_rate_at_refund: str(refund.kas_filing_rate_at_refund),
      });
    }
  });
  return rows;
}

function refundRateValues(storedRate: unknown, storedValue: unknown): [string | null, string | null] {
  const rate = str(storedRate);
  if (rate === null || rate.trim() === "") return [null, null];
  const value = str(storedValue);
  return [rate, value === "" ? null : value];
}

function gatewayCsvShape(header: readonly string[]): "legacy_refund" | "usd_refund_rates" | "filing_rates" | "other" {
  const n = header.length;
  if (
    n >= 3 &&
    header[n - 3] === "filing_currency" &&
    header[n - 2] === "kas_filing_rate_at_sale" &&
    header[n - 1] === "kas_filing_rate_at_refund"
  ) {
    return "filing_rates";
  }
  if (n >= 2 && header[n - 2] === "refund_kas_usd_rate" && header[n - 1] === "refund_usd_value") {
    return "usd_refund_rates";
  }
  if (n >= 2 && header[n - 2] === "refund_asset" && header[n - 1] === "refund_asset_amount") {
    return "legacy_refund";
  }
  return "other";
}

/**
 * Sanitizes every column of a proxied gateway CSV with the spreadsheet formula-injection guard
 * (=, +, -, @, tab, CR prefixes) and ensures the filing currency rate columns appear at the end.
 */
export function sanitizeGatewayCsv(text: string): string {
  if (!text) return text;
  const hasBom = text.startsWith("\uFEFF");
  const body = hasBom ? text.slice(1) : text;
  const records: { cells: string[]; ending: string }[] = [];
  let cells: string[] = [];
  let start = 0;
  let quoted = false;
  const pushCell = (end: number) => {
    const raw = body.slice(start, end);
    cells.push(raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"') ? raw.slice(1, -1).replace(/""/g, '"') : raw);
  };
  const finishRow = (end: number, ending: string) => {
    pushCell(end);
    records.push({ cells, ending });
    cells = [];
  };
  for (let i = 0; i < body.length; i++) {
    const ch = body[i];
    if (ch === '"') {
      if (quoted && body[i + 1] === '"') i++;
      else quoted = !quoted;
    } else if (!quoted && ch === ",") {
      pushCell(i);
      start = i + 1;
    } else if (!quoted && (ch === "\n" || ch === "\r")) {
      const ending = ch === "\r" && body[i + 1] === "\n" ? "\r\n" : ch;
      finishRow(i, ending);
      i += ending.length - 1;
      start = i + 1;
    }
  }
  if (quoted) return text;
  if (start < body.length || cells.length > 0) finishRow(body.length, "");
  const header = records[0]?.cells;
  if (!header || header.length === 0) return text;
  const shape = gatewayCsvShape(header);
  const rowType = header.indexOf("row_type");

  const out = records
    .map((record, index) => {
      if (index === 0) {
        const cols = [...record.cells];
        if (shape === "legacy_refund") {
          cols.push("refund_kas_usd_rate", "refund_usd_value", "filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund");
        } else if (shape === "usd_refund_rates") {
          cols.push("filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund");
        }
        return cols.map((c) => csvField(c)).join(",") + record.ending;
      }
      if (record.cells.length === 1 && record.cells[0] === "") return record.ending;
      const row = [...record.cells];
      if (shape === "legacy_refund" && row.length === header.length) {
        row.push("", "", "", "", "");
      } else if (shape === "usd_refund_rates" && row.length === header.length) {
        const n = row.length;
        const [rate, value] =
          rowType >= 0 && row[rowType] === "refund"
            ? refundRateValues(row[n - 2], row[n - 1])
            : [null, null];
        row[n - 2] = rate ?? "";
        row[n - 1] = value ?? "";
        row.push("", "", "");
      } else if (shape === "filing_rates" && row.length === header.length) {
        const n = row.length;
        const isRefund = rowType >= 0 && row[rowType] === "refund";
        const [rate, value] = isRefund ? refundRateValues(row[n - 5], row[n - 4]) : [null, null];
        row[n - 5] = rate ?? "";
        row[n - 4] = value ?? "";
      }
      return row.map((cell) => csvField(cell)).join(",") + record.ending;
    })
    .join("");
  return (hasBom ? "\uFEFF" : "") + out;
}

/** Backwards-compatible alias for sanitizeGatewayCsv. */
export function appendGatewayRefundRates(text: string): string {
  return sanitizeGatewayCsv(text);
}

function needsRefundDetails(order: PayOrder): boolean {
  if (Array.isArray(order.refunds)) return false;
  const count = parseSompi(order.refund_count);
  if (count !== null && count > 0n) return true;
  const refunded = parseSompi(order.refunded_sompi) ?? exactKasToSompi(str(order.refunded_kas));
  return refunded !== null && refunded > 0n;
}

/** The order list omits individual refunds; load them from the existing JSON export only when needed. */
export async function attachPayOrderRefunds(
  orders: readonly PayOrder[],
  range: { from: string; to: string },
  fetchImpl: typeof fetch = fetch,
): Promise<PayOrder[]> {
  const missing = orders.filter(needsRefundDetails);
  if (missing.length === 0) return [...orders];

  async function load(url: string): Promise<unknown> {
    const res = await fetchImpl(url, { credentials: "same-origin", cache: "no-store" });
    if (!res.ok) throw new Error("Refunds could not be loaded (HTTP " + res.status + ").");
    return res.json();
  }

  const found = new Map<string, PayRefund[]>();
  const qs = new URLSearchParams({ format: "json", from: range.from, to: range.to });
  const bulk = (await load("/api/pay/export?" + qs.toString())) as { orders?: PayOrder[] } | null;
  for (const order of Array.isArray(bulk?.orders) ? bulk.orders : []) {
    if (Array.isArray(order.refunds)) found.set(order.session_id, order.refunds);
  }

  const remaining = missing.filter((order) => !found.has(order.session_id));
  for (let start = 0; start < remaining.length; start += 5) {
    await Promise.all(
      remaining.slice(start, start + 5).map(async (order) => {
        const detail = (await load("/api/pay/orders/" + encodeURIComponent(order.session_id))) as PayOrder | null;
        if (!detail || !Array.isArray(detail.refunds)) {
          throw new Error("Refunds could not be loaded. Try exporting again.");
        }
        found.set(order.session_id, detail.refunds);
      }),
    );
  }
  return orders.map((order) =>
    !Array.isArray(order.refunds) && found.has(order.session_id) && needsRefundDetails(order)
      ? { ...order, refunds: found.get(order.session_id)! }
      : order,
  );
}

/** "kasgate-settlements-2026-12-17.csv" style file name (UTC date). */
export function exportFileName(kind: string, ext: "csv" | "json", now: Date = new Date()): string {
  return "kasgate-" + kind + "-" + now.toISOString().slice(0, 10) + "." + ext;
}
