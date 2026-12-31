import { GATEWAY_PUBLIC_URL, IS_TESTNET, KASPA_NETWORK } from "./config";
import { exactKasToSompi, formatExactKas, parseSompi, plainExactKas } from "./exact-kas";
import { payOrderSignedReceiptHref } from "./dashboard-ux";
import { sessionSignedReceiptHref, type PaySessionV2 } from "./pay-links";
import type { PayOrder } from "./pay-ops";

export const PAY_SESSION_ID_RE = /^pay_[0-9a-f]{32}$/;
const HEX_64_RE = /^[0-9a-f]{64}$/;
const EVM_TX_RE = /^0x[0-9a-f]{64}$/;
const SOLANA_TX_RE = /^[1-9A-HJ-NP-Za-km-z]{32,100}$/;

export const ALLOWED_EXPLORER_HOSTS: ReadonlySet<string> = new Set([
  "explorer.kaspa.org",
  "explorer-tn10.kaspa.org",
  "tn10.kaspa.stream",
  "kaspa.stream",
  "basescan.org",
  "sepolia.basescan.org",
  "bscscan.com",
  "testnet.bscscan.com",
  "solscan.io",
  "explorer.solana.com",
]);

export interface BuyerReceiptLineItem {
  name: string;
  quantity: number;
  unit_price_usd: string;
  total_usd: string;
  sku: string | null;
}

export interface BuyerReceiptKaspaTx {
  txid: string;
  explorer_url: string | null;
}

export interface BuyerReceiptPayoutTx {
  asset: string;
  chain: string;
  tx_hash: string;
  explorer_url: string | null;
  status: string;
}

export interface BuyerReceiptSignedProof {
  signed: boolean;
  receipt_id: string | null;
  key_id: string | null;
  signature: string | null;
  keys_url: string | null;
  receipt_url: string | null;
  proof: Record<string, unknown> | null;
}

export interface BuyerTaxReceipt {
  session_id: string;
  order_id: string | null;
  invoice_id: string | null;
  receipt_id: string | null;
  network: string;
  status: string;
  merchant_name: string;
  created_at: string | null;
  settled_at: string | null;
  rate_locked_at: string | null;
  amount_usd: string | null;
  fiat_currency?: string | null;
  fiat_amount?: string | null;
  usd_fiat_rate?: string | null;
  settlement_currency?: string | null;
  settlement_currency_note?: string | null;
  kas_amount: string | null;
  gross_sompi: string | number | null;
  kas_usd_rate: string | null;
  platform_fee_kas: string | null;
  platform_fee_sompi?: string | number | null;
  platform_fee_usd: string | null;
  net_settlement_kas: string | null;
  net_settlement_sompi?: string | number | null;
  net_settlement_usd: string | null;
  settlement_asset: string;
  settlement_chain: string | null;
  rail: string | null;
  line_items: BuyerReceiptLineItem[];
  kaspa_input_tx: BuyerReceiptKaspaTx | null;
  direct_kas_settlement_tx?: BuyerReceiptKaspaTx | null;
  payout_tx: BuyerReceiptPayoutTx | null;
  /** Completed refunds, or null when the order has none. Optional so older receipt builders stay valid. */
  refund_summary?: BuyerReceiptRefundSummary | null;
  signed_receipt: BuyerReceiptSignedProof;
}

/**
 * Public UI copy constants for the Unified Order Audit and Tax Receipt surfaces.
 * Kept strictly free of em dashes, en dashes, prose hyphens, partner names, and version tags.
 */
export const BUYER_RECEIPT_COPY = {
  cardTitle: "Unified Order Audit & Tax Receipt",
  cardSubtitle: "One click tax receipt download and on chain audit trail. No sign up required.",
  downloadCsv: "Download Tax CSV",
  downloadingCsv: "Downloading CSV...",
  printOrSavePdf: "Print or Save PDF",
  openReceiptLink: "Open receipt link",
  taxCsvShort: "Tax CSV",
  orderIdLabel: "Order ID",
  sessionIdLabel: "Session ID",
  receiptIdLabel: "Receipt ID",
  merchantLabel: "Merchant",
  settledAtLabel: "Settled (UTC)",
  networkLabel: "Network",
  totalPaidUsdLabel: "Total paid (USD)",
  paidKasLabel: "Paid amount (KAS)",
  lockedRateLabel: "Locked USD rate",
  netSettlementLabel: "Net settlement",
  platformFeeLabel: "Platform fee",
  lineItemsHeading: "Tax line items",
  itemCol: "Item",
  qtyCol: "Qty",
  unitUsdCol: "Unit USD",
  totalUsdCol: "Total USD",
  kaspaInputHeading: "Kaspa input transaction",
  payoutHeading: "Stablecoin payout transaction",
  settlementHeading: "Settlement",
  directKasLabel: "Direct Kaspa settlement",
  directKasNote: "Settled directly to the merchant Kaspa address with no stablecoin conversion.",
  viewKaspaExplorer: "View on Kaspa Explorer",
  signedReceiptHeading: "Signed receipt verification",
  verifiedBadge: "Signed",
  pendingBadge: "Pending",
  keyIdLabel: "Key ID",
  signatureLabel: "Signature",
  publicKeysLink: "Public keys",
  signedReceiptJsonLink: "Signed receipt JSON",
  notAvailable: "Not available",
  receiptNotFoundTitle: "Receipt not found",
  receiptNotFoundBody: "Tax receipts are issued once a payment is confirmed and settled. Check the receipt link with the merchant if your payment is still confirming.",
  loadingReceipt: "Loading tax receipt...",
  retryLoad: "Try again",
  backToHome: "Return to KasGate",
  refundHeading: "Refund",
  refundedFull: "Refunded",
  refundedPartial: "Partially refunded",
  refundedAmountLabel: "Refunded amount",
  refundTxLabel: "Refund transaction",
  viewRefundExplorer: "View refund on explorer",
} as const;

export function isValidPaySessionId(value: unknown): value is string {
  return typeof value === "string" && PAY_SESSION_ID_RE.test(value);
}

/**
 * Validates an external blockchain explorer URL against a strict HTTPS host allowlist.
 * Rejects javascript:, data:, http:, credentials, and unknown origins.
 */
export function safeExplorerUrl(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:") return null;
  if (parsed.username || parsed.password) return null;
  if (!ALLOWED_EXPLORER_HOSTS.has(parsed.hostname.toLowerCase())) return null;
  return parsed.toString();
}

/**
 * Resolves a public gateway path (e.g. /.well-known/kasgate-keys.json or /v1/receipts/<txid>)
 * or an https:// URL on the same gateway origin. Rejects javascript:, data:, and foreign origins.
 */
export function safeGatewayPublicUrl(value: unknown, gatewayBase: string = GATEWAY_PUBLIC_URL): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const base = gatewayBase.replace(/\/+$/, "");
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) {
    if (/[\u0000-\u001f\u007f]/.test(trimmed)) return null;
    return base ? base + trimmed : trimmed;
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
  if (parsed.username || parsed.password) return null;
  if (base) {
    try {
      const baseUrl = new URL(base);
      if (parsed.origin.toLowerCase() !== baseUrl.origin.toLowerCase()) return null;
    } catch {
      return null;
    }
  }
  return parsed.toString();
}

export function isTestnetNetwork(network: string | null | undefined): boolean {
  if (!network) return IS_TESTNET;
  return network.toLowerCase().includes("testnet");
}

export function formatReceiptNetwork(network: string | null | undefined): string {
  return isTestnetNetwork(network) ? "Kaspa Testnet 10" : "Kaspa Mainnet";
}

export function buildKaspaExplorerUrl(txid: string | null | undefined, network?: string | null): string | null {
  if (typeof txid !== "string") return null;
  const clean = txid.trim().toLowerCase();
  if (!HEX_64_RE.test(clean)) return null;
  const base = isTestnetNetwork(network) ? "https://tn10.kaspa.stream/txs/" : "https://explorer.kaspa.org/txs/";
  return safeExplorerUrl(base + encodeURIComponent(clean));
}

export function buildPayoutExplorerUrl(
  txHash: string | null | undefined,
  chain: string | null | undefined,
  network?: string | null,
): string | null {
  if (typeof txHash !== "string" || typeof chain !== "string") return null;
  const rawHash = txHash.trim();
  const c = chain.trim().toLowerCase();
  if (!rawHash || !c) return null;
  const testnet = isTestnetNetwork(network);

  if (c === "base" || c.includes("base")) {
    const normalized = rawHash.startsWith("0x") || rawHash.startsWith("0X") ? "0x" + rawHash.slice(2).toLowerCase() : "0x" + rawHash.toLowerCase();
    if (!EVM_TX_RE.test(normalized)) return null;
    const base = testnet ? "https://sepolia.basescan.org/tx/" : "https://basescan.org/tx/";
    return safeExplorerUrl(base + encodeURIComponent(normalized));
  }
  if (c === "bnb" || c === "bsc" || c.includes("bnb") || c.includes("bsc")) {
    const normalized = rawHash.startsWith("0x") || rawHash.startsWith("0X") ? "0x" + rawHash.slice(2).toLowerCase() : "0x" + rawHash.toLowerCase();
    if (!EVM_TX_RE.test(normalized)) return null;
    const base = testnet ? "https://testnet.bscscan.com/tx/" : "https://bscscan.com/tx/";
    return safeExplorerUrl(base + encodeURIComponent(normalized));
  }
  if (c === "solana" || c.includes("sol")) {
    if (!SOLANA_TX_RE.test(rawHash)) return null;
    return safeExplorerUrl("https://solscan.io/tx/" + encodeURIComponent(rawHash));
  }
  return null;
}

export function payoutExplorerLabel(chain: string | null | undefined): string {
  const c = (chain ?? "").trim().toLowerCase();
  if (c.includes("base")) return "View on BaseScan";
  if (c.includes("bnb") || c.includes("bsc")) return "View on BscScan";
  if (c.includes("sol")) return "View on Solscan";
  return "View payout explorer";
}

export function formatChainDisplayName(chain: string | null | undefined): string {
  const c = (chain ?? "").trim().toLowerCase();
  if (c === "base") return "Base";
  if (c === "bnb" || c === "bsc") return "BNB Smart Chain";
  if (c === "solana") return "Solana";
  if (c === "kaspa") return "Kaspa";
  return chain?.trim() || "Kaspa";
}

export function formatUtcTimestamp(iso: string | null | undefined): string {
  if (!iso || typeof iso !== "string") return BUYER_RECEIPT_COPY.notAvailable;
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return BUYER_RECEIPT_COPY.notAvailable;
  const formatted = new Intl.DateTimeFormat("en-US", {
    timeZone: "UTC",
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(ms));
  return formatted + " UTC";
}

export function formatUsdAmount(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return BUYER_RECEIPT_COPY.notAvailable;
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return BUYER_RECEIPT_COPY.notAvailable;
  return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export function formatKasAmount(value: string | number | null | undefined, sompi?: unknown): string {
  const exact = parseSompi(sompi) ?? exactKasToSompi(value);
  if (exact === null) return BUYER_RECEIPT_COPY.notAvailable;
  return formatExactKas(exact) + " KAS";
}

function receiptCsvKas(value: string | number | null | undefined, sompi?: unknown): string {
  const exact = parseSompi(sompi) ?? exactKasToSompi(value);
  if (exact !== null) return plainExactKas(exact);
  return value === null || value === undefined ? "" : String(value);
}

function optionalSompi(value: unknown): string | number | null {
  return typeof value === "number" || typeof value === "string" ? value : null;
}

/** Rewrites only the kas_amount cells of a gateway receipt CSV, preserving every other character. */
export function normalizeBuyerTaxReceiptCsv(csvText: string): string {
  type Cell = { start: number; end: number };
  const rows: Cell[][] = [];
  let row: Cell[] = [];
  let start = csvText.charCodeAt(0) === 0xfeff ? 1 : 0;
  let quoted = false;
  for (let i = start; i < csvText.length; i++) {
    const ch = csvText[i];
    if (ch === '"') {
      if (quoted && csvText[i + 1] === '"') {
        i++;
      } else {
        quoted = !quoted;
      }
    } else if (!quoted && ch === ",") {
      row.push({ start, end: i });
      start = i + 1;
    } else if (!quoted && (ch === "\r" || ch === "\n")) {
      row.push({ start, end: i });
      rows.push(row);
      row = [];
      if (ch === "\r" && csvText[i + 1] === "\n") i++;
      start = i + 1;
    }
  }
  if (start < csvText.length || row.length > 0) {
    row.push({ start, end: csvText.length });
    rows.push(row);
  }
  if (quoted || rows.length === 0) return csvText;
  const decode = (cell: Cell): string => {
    const raw = csvText.slice(cell.start, cell.end);
    return raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"') ? raw.slice(1, -1).replace(/""/g, '"') : raw;
  };
  const index = rows[0]!.findIndex((cell) => decode(cell) === "kas_amount");
  if (index < 0) return csvText;
  let output = "";
  let last = 0;
  for (const cells of rows.slice(1)) {
    const cell = cells[index];
    if (!cell) continue;
    const value = decode(cell);
    const sompi = exactKasToSompi(value);
    if (sompi === null) continue;
    output += csvText.slice(last, cell.start) + plainExactKas(sompi);
    last = cell.end;
  }
  return output + csvText.slice(last);
}

export function formatLockedRate(rate: string | number | null | undefined): string {
  if (rate === null || rate === undefined || rate === "") return BUYER_RECEIPT_COPY.notAvailable;
  const n = typeof rate === "number" ? rate : Number(rate);
  if (!Number.isFinite(n) || n <= 0) return BUYER_RECEIPT_COPY.notAvailable;
  return "1 KAS = $" + n.toFixed(4);
}

function asNonEmptyString(value: unknown): string | null {
  if (typeof value === "string") {
    const t = value.trim();
    return t.length > 0 ? t : null;
  }
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return null;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function itemText(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function detailedItemName(rec: Record<string, unknown>): string | null {
  const product = asRecord(rec.product);
  return (
    itemText(rec.name) ??
    itemText(rec.title) ??
    itemText(rec.item_name) ??
    itemText(rec.product_name) ??
    itemText(product?.name) ??
    itemText(product?.title) ??
    itemText(rec.description)
  );
}

function hasLineItems(raw: unknown): raw is unknown[] {
  return Array.isArray(raw) && raw.some((item) => asRecord(item) !== null);
}

function payOrderItemName(order: PayOrder): string | null {
  const itemized = asRecord(order.itemized_receipt);
  const proof = asRecord(order.receipt_proof);
  const inner = asRecord(proof?.proof);
  const product = asRecord(order.product);
  const candidates = [
    order.item_name,
    order.product_name,
    order.title,
    order.link_title,
    order.item,
    product?.name,
    product?.title,
    itemized?.item_name,
    itemized?.product_name,
    itemized?.title,
    proof?.item_name,
    proof?.product_name,
    inner?.item_name,
    inner?.product_name,
    order.description,
  ];
  for (const candidate of candidates) {
    const name = itemText(candidate);
    if (name) return name;
  }
  return null;
}

export function normalizeLineItems(
  raw: unknown,
  fallbackName?: string | null,
  fallbackUsd?: string | null,
  useOrderNames = false,
): BuyerReceiptLineItem[] {
  const out: BuyerReceiptLineItem[] = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      const rec = asRecord(item);
      if (!rec) continue;
      const name = useOrderNames
        ? (detailedItemName(rec) ?? itemText(fallbackName) ?? "Payment")
        : (asNonEmptyString(rec.name) ?? asNonEmptyString(rec.title) ?? "Order item");
      const qtyRaw = typeof rec.quantity === "number" ? rec.quantity : Number(rec.quantity ?? 1);
      const quantity = Number.isFinite(qtyRaw) && qtyRaw > 0 ? Math.round(qtyRaw) : 1;
      const unitUsd =
        asNonEmptyString(rec.unit_price_usd) ??
        asNonEmptyString(rec.unit_amount_usd) ??
        asNonEmptyString(rec.price_usd) ??
        (useOrderNames ? asNonEmptyString(rec.unit_usd) : null) ??
        "0.00";
      const totalUsd =
        asNonEmptyString(rec.total_usd) ??
        asNonEmptyString(rec.line_total_usd) ??
        (Number.isFinite(Number(unitUsd)) ? (Number(unitUsd) * quantity).toFixed(2) : "0.00");
      const sku = asNonEmptyString(rec.sku);
      out.push({ name, quantity, unit_price_usd: unitUsd, total_usd: totalUsd, sku });
    }
  }
  if (out.length === 0 && fallbackUsd && Number.isFinite(Number(fallbackUsd))) {
    const fixed = Number(fallbackUsd).toFixed(2);
    out.push({
      name: asNonEmptyString(fallbackName) ?? "Payment",
      quantity: 1,
      unit_price_usd: fixed,
      total_usd: fixed,
      sku: null,
    });
  }
  return out;
}

export type BuyerRefundOverallStatus = "partial" | "full";

export interface BuyerReceiptRefund {
  refund_id: string | null;
  asset: "KAS" | "USDC" | "USDT";
  chain: string | null;
  /** Exact amount in the asset's base units (sompi for KAS, 1e-6 for USDC and USDT), as a decimal integer string. */
  amount_base_units: string | null;
  /** Display amount in the asset's own decimals, for example "1.50000001 KAS" or "2.500000 USDC". */
  amount_display: string;
  txid: string | null;
  explorer_url: string | null;
  completed_at: string | null;
}

export interface BuyerReceiptRefundSummary {
  status: BuyerRefundOverallStatus;
  refunds: BuyerReceiptRefund[];
  /** Totals per asset, in the order the assets first appear. */
  totals: { asset: "KAS" | "USDC" | "USDT"; amount_display: string }[];
}

const REFUND_ASSET_DECIMALS: Record<"KAS" | "USDC" | "USDT", number> = { KAS: 8, USDC: 6, USDT: 6 };

function refundAsset(value: unknown): "KAS" | "USDC" | "USDT" | null {
  const asset = asNonEmptyString(value)?.toUpperCase();
  return asset === "KAS" || asset === "USDC" || asset === "USDT" ? asset : null;
}

/** Exact decimal string (or safe integer) to base units at the given decimals, without floating point. Null if inexact. */
function decimalToBaseUnits(value: unknown, decimals: number): bigint | null {
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value < 0) return null;
    return BigInt(value) * 10n ** BigInt(decimals);
  }
  if (typeof value !== "string") return null;
  const match = /^(\d+)(?:\.(\d+))?$/.exec(value.trim());
  if (!match) return null;
  const fraction = match[2] ?? "";
  if (fraction.length > decimals && /[1-9]/.test(fraction.slice(decimals))) return null;
  const kept = fraction.slice(0, decimals).padEnd(decimals, "0");
  return BigInt(match[1] + kept);
}

function baseUnitsValue(value: unknown): bigint | null {
  if (typeof value === "number") return Number.isSafeInteger(value) && value >= 0 ? BigInt(value) : null;
  if (typeof value === "string" && /^\d+$/.test(value.trim())) return BigInt(value.trim());
  return null;
}

function groupThousands(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** Formats base units with exactly the asset's decimals (KAS 8, USDC and USDT 6). */
export function formatRefundAssetAmount(asset: "KAS" | "USDC" | "USDT", baseUnits: bigint): string {
  const decimals = REFUND_ASSET_DECIMALS[asset];
  if (asset === "KAS") return formatExactKas(baseUnits) + " KAS";
  const scale = 10n ** BigInt(decimals);
  return groupThousands((baseUnits / scale).toString()) + "." + (baseUnits % scale).toString().padStart(decimals, "0") + " " + asset;
}

function refundAmountBaseUnits(rec: Record<string, unknown>, asset: "KAS" | "USDC" | "USDT"): bigint | null {
  const decimals = REFUND_ASSET_DECIMALS[asset];
  const explicit = baseUnitsValue(rec.amount_base_units);
  if (explicit !== null) return explicit;
  if (rec.refund_asset_amount !== undefined && rec.refund_asset_amount !== null) {
    const units = decimalToBaseUnits(rec.refund_asset_amount, decimals);
    if (units !== null) return units;
  }
  if (asset === "KAS") {
    const sompi = parseSompi(rec.refund_sompi);
    if (sompi !== null) return sompi;
    return exactKasToSompi(asNonEmptyString(rec.refund_kas));
  }
  // Stablecoin refunds are recorded at the USD value paid out, which the export writes as the asset amount.
  return decimalToBaseUnits(rec.refund_usd, decimals);
}

function isCompletedRefund(rec: Record<string, unknown>): boolean {
  const status = asNonEmptyString(rec.status)?.toLowerCase();
  if (status) return status === "completed";
  return Boolean(asNonEmptyString(rec.txid) ?? asNonEmptyString(rec.tx_hash)) || Boolean(asNonEmptyString(rec.completed_at));
}

/**
 * Refund summary for a buyer receipt, or null when nothing was refunded (the receipt then shows no refund section).
 * Reads the proposed public receipt fields (refund_status, refunds[].amount_base_units, refunds[].txid) and falls back
 * to the merchant order refund fields (refund_sompi, refund_kas, refund_usd, refund_asset_amount, tx_hash).
 */
export function normalizeReceiptRefunds(
  source: Record<string, unknown>,
  context: { network: string; settlementChain: string | null; grossSompi: bigint | null; amountUsd: string | null },
): BuyerReceiptRefundSummary | null {
  const resolved = resolveRefundStatus(source, context);
  if (resolved === "none") return null;
  const rows = Array.isArray(source.refunds) ? source.refunds : [];
  const refunds: BuyerReceiptRefund[] = [];
  const unitsByAsset = new Map<"KAS" | "USDC" | "USDT", bigint>();
  for (const raw of rows) {
    const rec = asRecord(raw);
    if (!rec || !isCompletedRefund(rec)) continue;
    const asset = refundAsset(rec.asset) ?? refundAsset(rec.refund_asset) ?? "KAS";
    const units = refundAmountBaseUnits(rec, asset);
    const txid = asNonEmptyString(rec.txid) ?? asNonEmptyString(rec.tx_hash);
    const chain = asNonEmptyString(rec.chain) ?? (asset === "KAS" ? "kaspa" : context.settlementChain);
    const explorer =
      safeExplorerUrl(rec.explorer_url) ??
      (txid ? (asset === "KAS" ? buildKaspaExplorerUrl(txid, context.network) : buildPayoutExplorerUrl(txid, chain, context.network)) : null);
    if (units !== null) unitsByAsset.set(asset, (unitsByAsset.get(asset) ?? 0n) + units);
    refunds.push({
      refund_id: asNonEmptyString(rec.refund_id),
      asset,
      chain,
      amount_base_units: units === null ? null : units.toString(),
      amount_display: units === null ? BUYER_RECEIPT_COPY.notAvailable : formatRefundAssetAmount(asset, units),
      txid,
      explorer_url: explorer,
      completed_at: asNonEmptyString(rec.completed_at),
    });
  }
  const status: BuyerRefundOverallStatus = resolved;
  const totals = [...unitsByAsset.entries()].map(([asset, units]) => ({ asset, amount_display: formatRefundAssetAmount(asset, units) }));
  return { status, refunds, totals };
}

/** Exact USD value in millionths, rounded down, for comparing refund totals. */
function usdUnits(value: unknown): bigint | null {
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value < 0) return null;
    value = String(value);
  }
  if (typeof value !== "string") return null;
  const match = /^(\d+)(?:\.(\d+))?$/.exec(value.trim());
  if (!match) return null;
  return BigInt(match[1] + (match[2] ?? "").slice(0, 6).padEnd(6, "0"));
}

/**
 * Local fallback used only when the gateway does not send refund_status. Mirrors the gateway rule
 * (app.buyer_receipts.refund_summary): full when completed refunds cover the order in KAS (sompi) or in USD.
 */
function inferRefundStatus(
  completed: Record<string, unknown>[],
  context: { grossSompi: bigint | null; amountUsd: string | null },
): BuyerRefundOverallStatus {
  let sompi = 0n;
  let usd = 0n;
  for (const rec of completed) {
    const asset = refundAsset(rec.asset) ?? refundAsset(rec.refund_asset) ?? "KAS";
    const rowSompi =
      parseSompi(rec.refund_sompi) ??
      (asset === "KAS" ? (baseUnitsValue(rec.amount_base_units) ?? exactKasToSompi(asNonEmptyString(rec.refund_kas))) : null);
    if (rowSompi !== null) sompi += rowSompi;
    const rowUsd = usdUnits(rec.refund_usd) ?? (asset !== "KAS" ? refundAmountBaseUnits(rec, asset) : null);
    if (rowUsd !== null) usd += rowUsd;
  }
  const totalUsd = usdUnits(context.amountUsd);
  if (context.grossSompi !== null && context.grossSompi > 0n && sompi >= context.grossSompi) return "full";
  if (totalUsd !== null && totalUsd > 0n && usd >= totalUsd) return "full";
  return "partial";
}

function gatewayRefundStatus(value: unknown): "none" | BuyerRefundOverallStatus | null {
  if (typeof value !== "string") return null;
  const v = value.trim().toLowerCase();
  return v === "none" || v === "partial" || v === "full" ? v : null;
}

/**
 * Shared refund status for the public receipt and the dashboard order preview.
 * The gateway refund_status (none, partial, full) is the source of truth; the local rule applies only when it is missing.
 */
export function resolveRefundStatus(
  source: Record<string, unknown>,
  context: { grossSompi: bigint | null; amountUsd: string | null },
): "none" | BuyerRefundOverallStatus {
  const declared = gatewayRefundStatus(source.refund_status);
  if (declared !== null) return declared;
  const rows = Array.isArray(source.refunds) ? source.refunds : [];
  const completed = rows.map(asRecord).filter((rec): rec is Record<string, unknown> => rec !== null && isCompletedRefund(rec));
  if (completed.length === 0) return "none";
  return inferRefundStatus(completed, context);
}

export function normalizeBuyerTaxReceipt(raw: unknown, gatewayBase: string = GATEWAY_PUBLIC_URL): BuyerTaxReceipt | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const sessionId = asNonEmptyString(rec.session_id);
  if (!sessionId || !isValidPaySessionId(sessionId)) return null;

  const network = asNonEmptyString(rec.network) ?? KASPA_NETWORK;
  const amountUsd = asNonEmptyString(rec.amount_usd);
  const merchantName =
    asNonEmptyString(rec.merchant_name) ??
    asNonEmptyString(rec.merchant_display_name) ??
    asNonEmptyString(rec.display_name) ??
    "KasGate Merchant";
  const settlementAsset = (asNonEmptyString(rec.settlement_asset) ?? "KAS").toUpperCase();
  const settlementChain = asNonEmptyString(rec.settlement_chain);

  const kaspaTxRec = asRecord(rec.kaspa_input_tx);
  const kaspaTxid = asNonEmptyString(kaspaTxRec?.txid);
  const kaspaInputTx: BuyerReceiptKaspaTx | null = kaspaTxid
    ? {
        txid: kaspaTxid,
        explorer_url: safeExplorerUrl(kaspaTxRec?.explorer_url) ?? buildKaspaExplorerUrl(kaspaTxid, network),
      }
    : null;

  const payoutRec = asRecord(rec.payout_tx);
  const payoutHash = asNonEmptyString(payoutRec?.tx_hash);
  const payoutChain = asNonEmptyString(payoutRec?.chain) ?? settlementChain ?? "";
  const payoutTx: BuyerReceiptPayoutTx | null = payoutHash
    ? {
        asset: (asNonEmptyString(payoutRec?.asset) ?? settlementAsset).toUpperCase(),
        chain: payoutChain,
        tx_hash: payoutHash,
        explorer_url: safeExplorerUrl(payoutRec?.explorer_url) ?? buildPayoutExplorerUrl(payoutHash, payoutChain, network),
        status: asNonEmptyString(payoutRec?.status) ?? "settled",
      }
    : null;

  const signedRec = asRecord(rec.signed_receipt);
  const proof = asRecord(signedRec?.proof);
  const signed = Boolean(signedRec?.signed) || Boolean(proof && Object.keys(proof).length > 0);
  const keysUrl =
    safeGatewayPublicUrl(signedRec?.keys_url, gatewayBase) ??
    safeGatewayPublicUrl("/.well-known/kasgate-keys.json", gatewayBase);
  const receiptUrl = signed ? safeGatewayPublicUrl(signedRec?.receipt_url, gatewayBase) : null;

  return {
    session_id: sessionId,
    order_id: asNonEmptyString(rec.order_id),
    invoice_id: asNonEmptyString(rec.invoice_id),
    receipt_id: asNonEmptyString(rec.receipt_id) ?? asNonEmptyString(signedRec?.receipt_id),
    network,
    status: asNonEmptyString(rec.status) ?? "settled",
    merchant_name: merchantName,
    created_at: asNonEmptyString(rec.created_at),
    settled_at: asNonEmptyString(rec.settled_at),
    rate_locked_at: asNonEmptyString(rec.rate_locked_at),
    amount_usd: amountUsd,
    fiat_currency: asNonEmptyString(rec.fiat_currency),
    fiat_amount: asNonEmptyString(rec.fiat_amount),
    usd_fiat_rate: asNonEmptyString(rec.usd_fiat_rate),
    settlement_currency: asNonEmptyString(rec.settlement_currency),
    settlement_currency_note: asNonEmptyString(rec.settlement_currency_note),
    kas_amount: asNonEmptyString(rec.kas_amount),
    gross_sompi:
      typeof rec.gross_sompi === "number" || typeof rec.gross_sompi === "string" ? rec.gross_sompi : null,
    kas_usd_rate: asNonEmptyString(rec.kas_usd_rate),
    platform_fee_kas: asNonEmptyString(rec.platform_fee_kas),
    platform_fee_sompi: optionalSompi(rec.platform_fee_sompi),
    platform_fee_usd: asNonEmptyString(rec.platform_fee_usd),
    net_settlement_kas: asNonEmptyString(rec.net_settlement_kas),
    net_settlement_sompi: optionalSompi(rec.net_settlement_sompi),
    net_settlement_usd: asNonEmptyString(rec.net_settlement_usd),
    settlement_asset: settlementAsset,
    settlement_chain: settlementChain,
    rail: asNonEmptyString(rec.rail),
    line_items: normalizeLineItems(rec.line_items, merchantName, amountUsd),
    kaspa_input_tx: kaspaInputTx,
    payout_tx: payoutTx,
    refund_summary: normalizeReceiptRefunds(rec, {
      network,
      settlementChain,
      grossSompi: parseSompi(rec.gross_sompi) ?? exactKasToSompi(asNonEmptyString(rec.kas_amount)),
      amountUsd,
    }),
    signed_receipt: {
      signed,
      receipt_id: asNonEmptyString(signedRec?.receipt_id) ?? asNonEmptyString(rec.receipt_id),
      key_id: asNonEmptyString(signedRec?.key_id) ?? asNonEmptyString(proof?.key_id),
      signature: asNonEmptyString(signedRec?.signature) ?? asNonEmptyString(proof?.signature),
      keys_url: keysUrl,
      receipt_url: receiptUrl,
      proof,
    },
  };
}

/** Builds a BuyerTaxReceipt fallback from a confirmed PaySessionV2 on hosted checkout. */
export function fromPaySession(
  session: PaySessionV2,
  link?: {
    merchant_display_name?: string | null;
    title?: string | null;
    settlement_asset?: string | null;
    settlement_chain?: string | null;
  } | null,
  gatewayBase: string = GATEWAY_PUBLIC_URL,
): BuyerTaxReceipt {
  const rec = session as unknown as Record<string, unknown>;
  const network = asNonEmptyString(rec.network) ?? KASPA_NETWORK;
  const amountUsd = asNonEmptyString(session.amount_usd);
  const kasAmount = asNonEmptyString(session.kas_amount);
  const txid = asNonEmptyString(session.txid ?? session.kas_tx_id);
  const settlementAsset = (
    asNonEmptyString(rec.settlement_asset) ??
    asNonEmptyString(link?.settlement_asset) ??
    "KAS"
  ).toUpperCase();
  const settlementChain =
    asNonEmptyString(rec.settlement_chain) ??
    asNonEmptyString(link?.settlement_chain) ??
    (settlementAsset === "KAS" ? "kaspa" : null);

  const payoutHash = asNonEmptyString(rec.settlement_tx_hash) ?? asNonEmptyString(session.stablecoin_settlement?.payout_tx_hash);
  const payoutTx: BuyerReceiptPayoutTx | null = payoutHash
    ? {
        asset: settlementAsset,
        chain: settlementChain ?? "",
        tx_hash: payoutHash,
        explorer_url: buildPayoutExplorerUrl(payoutHash, settlementChain, network),
        status: asNonEmptyString(session.stablecoin_settlement?.status) ?? "settled",
      }
    : null;

  const signedPath = sessionSignedReceiptHref(session);
  const proof = asRecord(session.receipt);
  const signed = Boolean(signedPath) || Boolean(proof && Object.keys(proof).length > 0);

  return {
    session_id: session.session_id,
    order_id: asNonEmptyString(rec.order_id),
    invoice_id: asNonEmptyString(rec.invoice_id),
    receipt_id: asNonEmptyString(rec.receipt_id),
    network,
    status: asNonEmptyString(session.status) ?? "settled",
    merchant_name:
      asNonEmptyString(link?.merchant_display_name) ??
      asNonEmptyString(rec.merchant_name) ??
      asNonEmptyString(rec.merchant_display_name) ??
      asNonEmptyString(rec.display_name) ??
      "KasGate Merchant",
    created_at: asNonEmptyString(rec.created_at),
    settled_at: asNonEmptyString(rec.settled_at) ?? asNonEmptyString(rec.confirmed_at),
    rate_locked_at: asNonEmptyString(rec.rate_locked_at),
    amount_usd: amountUsd,
    fiat_currency: asNonEmptyString(rec.fiat_currency),
    fiat_amount: asNonEmptyString(rec.fiat_amount),
    usd_fiat_rate: asNonEmptyString(rec.usd_fiat_rate),
    settlement_currency: asNonEmptyString(rec.settlement_currency),
    settlement_currency_note: asNonEmptyString(rec.settlement_currency_note),
    kas_amount: kasAmount,
    gross_sompi:
      asNonEmptyString(rec.gross_sompi) ??
      asNonEmptyString(session.quoted_sompi) ??
      asNonEmptyString(session.required_sompi),
    kas_usd_rate: asNonEmptyString(session.kas_usd_rate ?? session.rate_usd_per_kas),
    platform_fee_kas: asNonEmptyString(rec.platform_fee_kas),
    platform_fee_sompi: optionalSompi(rec.platform_fee_sompi),
    platform_fee_usd: asNonEmptyString(rec.platform_fee_usd),
    net_settlement_kas: asNonEmptyString(rec.net_settlement_kas),
    net_settlement_sompi: optionalSompi(rec.net_settlement_sompi),
    net_settlement_usd: asNonEmptyString(rec.net_settlement_usd),
    settlement_asset: settlementAsset,
    settlement_chain: settlementChain,
    rail: asNonEmptyString(rec.rail),
    line_items: normalizeLineItems(rec.line_items, link?.title ?? asNonEmptyString(rec.item_name), amountUsd),
    kaspa_input_tx: txid ? { txid, explorer_url: buildKaspaExplorerUrl(txid, network) } : null,
    payout_tx: payoutTx,
    signed_receipt: {
      signed,
      receipt_id: asNonEmptyString(rec.receipt_id),
      key_id: asNonEmptyString(proof?.key_id),
      signature: asNonEmptyString(proof?.signature),
      keys_url: safeGatewayPublicUrl("/.well-known/kasgate-keys.json", gatewayBase),
      receipt_url: signedPath ? safeGatewayPublicUrl(signedPath, gatewayBase) : null,
      proof,
    },
  };
}

/** Builds a BuyerTaxReceipt from a merchant dashboard PayOrder (strictly gating signed receipt on receipt_proof). */
export function fromPayOrder(
  order: PayOrder,
  merchantName?: string | null,
  gatewayBase: string = GATEWAY_PUBLIC_URL,
): BuyerTaxReceipt {
  const network = asNonEmptyString((order as Record<string, unknown>).network) ?? KASPA_NETWORK;
  const amountUsd = asNonEmptyString(order.amount_usd);
  const settlementAsset = (asNonEmptyString(order.settlement_asset) ?? "KAS").toUpperCase();
  const settlementChain = asNonEmptyString(order.settlement_chain);
  const txid = asNonEmptyString(order.kas_tx_id);
  const settlementHash = asNonEmptyString(order.settlement_tx_hash);
  const isDirectKas = settlementAsset === "KAS";
  const payoutHash = isDirectKas ? null : settlementHash;
  const directSettlementHash = isDirectKas ? (settlementHash ?? txid) : null;
  const itemized = asRecord(order.itemized_receipt);
  const orderItems = hasLineItems(order.line_items) ? order.line_items : itemized?.line_items;

  const signedPath = payOrderSignedReceiptHref(order);
  const merchantProof = asRecord((order as { receipt_proof?: unknown }).receipt_proof);
  const publicSigned = asRecord(order.public_signed_receipt);
  const merchantSignature = merchantOrderSignature(order);
  const fallbackSigned = merchantSignature ? null : publicSigned;
  const proof = fallbackSigned ? asRecord(fallbackSigned.proof) : merchantProof;
  const signed = Boolean(itemText(merchantSignature ?? fallbackSigned?.signature));

  return {
    session_id: order.session_id,
    order_id: asNonEmptyString(order.order_id),
    invoice_id: asNonEmptyString(order.invoice_id),
    receipt_id: asNonEmptyString(order.receipt_id),
    network,
    status: asNonEmptyString(order.reconciliation_status) ?? asNonEmptyString(order.status) ?? "settled",
    // The dashboard merchant record is the same Merchant.display_name that the public receipt shows.
    merchant_name:
      asNonEmptyString(merchantName) ??
      asNonEmptyString((order as Record<string, unknown>).merchant_name) ??
      asNonEmptyString((order as Record<string, unknown>).merchant_display_name) ??
      asNonEmptyString((order as Record<string, unknown>).display_name) ??
      "KasGate Merchant",
    created_at: asNonEmptyString(order.created_at),
    settled_at: asNonEmptyString(order.settled_at),
    rate_locked_at: asNonEmptyString((order as Record<string, unknown>).rate_locked_at),
    amount_usd: amountUsd,
    fiat_currency: asNonEmptyString(order.fiat_currency),
    fiat_amount: asNonEmptyString(order.fiat_amount),
    usd_fiat_rate: asNonEmptyString(order.usd_fiat_rate),
    settlement_currency: asNonEmptyString((order as Record<string, unknown>).settlement_currency),
    settlement_currency_note: asNonEmptyString((order as Record<string, unknown>).settlement_currency_note),
    kas_amount: asNonEmptyString(order.kas_amount),
    gross_sompi: order.gross_sompi ?? null,
    kas_usd_rate: asNonEmptyString(order.kas_usd_rate),
    platform_fee_kas: asNonEmptyString(order.platform_fee_kas),
    platform_fee_sompi: optionalSompi(order.platform_fee_sompi),
    platform_fee_usd: asNonEmptyString((order as Record<string, unknown>).platform_fee_usd),
    net_settlement_kas: asNonEmptyString(order.net_settlement_kas),
    net_settlement_sompi: optionalSompi(order.net_settlement_sompi),
    net_settlement_usd: asNonEmptyString((order as Record<string, unknown>).net_settlement_usd),
    settlement_asset: settlementAsset,
    settlement_chain: settlementChain,
    rail: asNonEmptyString((order as Record<string, unknown>).rail),
    line_items: normalizeLineItems(orderItems, payOrderItemName(order), amountUsd, true),
    kaspa_input_tx: txid ? { txid, explorer_url: buildKaspaExplorerUrl(txid, network) } : null,
    refund_summary: normalizeReceiptRefunds(order as Record<string, unknown>, {
      network,
      settlementChain,
      grossSompi: parseSompi(order.gross_sompi) ?? exactKasToSompi(asNonEmptyString(order.kas_amount)),
      amountUsd,
    }),
    direct_kas_settlement_tx: directSettlementHash
      ? { txid: directSettlementHash, explorer_url: buildKaspaExplorerUrl(directSettlementHash, network) }
      : null,
    payout_tx: payoutHash
      ? {
          asset: settlementAsset,
          chain: settlementChain ?? "",
          tx_hash: payoutHash,
          explorer_url: buildPayoutExplorerUrl(payoutHash, settlementChain, network),
          status: String(order.reconciliation_status || "settled"),
        }
      : null,
    signed_receipt: {
      signed,
      receipt_id: asNonEmptyString(order.receipt_id) ?? asNonEmptyString(fallbackSigned?.receipt_id),
      key_id: asNonEmptyString(fallbackSigned?.key_id) ?? asNonEmptyString(proof?.key_id) ?? asNonEmptyString(merchantProof?.key_id),
      signature: merchantSignature ?? asNonEmptyString(fallbackSigned?.signature),
      keys_url: safeGatewayPublicUrl("/.well-known/kasgate-keys.json", gatewayBase),
      receipt_url: signedPath
        ? safeGatewayPublicUrl(signedPath, gatewayBase)
        : fallbackSigned
          ? safeGatewayPublicUrl(fallbackSigned.receipt_url, gatewayBase)
          : null,
      proof,
    },
  };
}

function merchantOrderSignature(order: PayOrder): string | null {
  const proof = asRecord(order.receipt_proof);
  // Gateway receipt proofs store the settlement signature in gateway_signature.
  return asNonEmptyString(proof?.signature) ?? itemText(proof?.gateway_signature);
}

const DEFAULT_PUBLIC_ITEM_NAME = "KasGate Pay purchase";

function orderItemName(value: string | null): string | null {
  return value === DEFAULT_PUBLIC_ITEM_NAME ? null : value;
}

/**
 * The merchant order list does not always include item names (for example a payment link title).
 * The public receipt of the same session has them, along with the signed receipt, so fill in missing fields from it.
 */
export async function withPublicReceiptItemNames(order: PayOrder, fetcher: typeof fetch = fetch): Promise<PayOrder> {
  if (!isOrderSettled(order) || !isValidPaySessionId(order.session_id)) return order;
  const itemized = asRecord(order.itemized_receipt);
  const own = hasLineItems(order.line_items) ? order.line_items : itemized?.line_items;
  const fallback = orderItemName(payOrderItemName(order));
  const ownName = (rec: Record<string, unknown>): string | null => orderItemName(detailedItemName(rec));
  const missingItems = hasLineItems(own)
    ? own.some((item) => {
        const rec = asRecord(item);
        return rec !== null && !ownName(rec) && !fallback;
      })
    : !fallback;
  const existingPublic = asRecord(order.public_signed_receipt);
  const missingSignature = !merchantOrderSignature(order) && !itemText(existingPublic?.signature);
  // The merchant order endpoint does not return refund_status; the public receipt of the same order does.
  const hasRefunds =
    (Array.isArray(order.refunds) && order.refunds.some((refund) => asRecord(refund)?.status === "completed")) ||
    (typeof order.refund_count === "number" && order.refund_count > 0);
  const missingRefundStatus = hasRefunds && gatewayRefundStatus(order.refund_status) === null;
  if (!missingItems && !missingSignature && !missingRefundStatus) return order;

  const warn = (details: string): void => {
    const orderId = itemText(order.order_id);
    // Session ids grant access to public receipts, so never use them as a fallback identifier.
    console.warn("Dashboard public receipt lookup failed.", {
      order_id: orderId && !/pay_[0-9a-f]{32}/i.test(orderId) ? orderId : null,
      error: details,
    });
  };

  let parsing = false;
  try {
    const response = await fetcher("/api/pay/receipts/" + encodeURIComponent(order.session_id), {
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      warn("HTTP " + response.status);
      return order;
    }
    parsing = true;
    const json: unknown = await response.json();
    parsing = false;
    const data = asRecord(json);
    if (!data) {
      warn("HTTP " + response.status + ": invalid receipt response");
      return order;
    }
    if (data.session_id !== order.session_id) {
      warn("HTTP " + response.status + ": receipt session does not match the order");
      return order;
    }
    const orderNetwork = itemText(order.network);
    const publicNetwork = itemText(data.network);
    if (orderNetwork && publicNetwork && orderNetwork !== publicNetwork) {
      warn("HTTP " + response.status + ": receipt network does not match the order");
      return order;
    }

    let result: PayOrder = order;
    if (missingRefundStatus) {
      const publicStatus = gatewayRefundStatus(data.refund_status);
      if (publicStatus !== null) result = { ...result, refund_status: publicStatus };
    }
    if (missingSignature) {
      const signedReceipt = asRecord(data.signed_receipt);
      const publicProof = asRecord(signedReceipt?.proof);
      const signature =
        itemText(signedReceipt?.signature) ??
        itemText(publicProof?.signature) ??
        itemText(publicProof?.gateway_signature);
      const orderReceiptId = itemText(order.receipt_id);
      const publicReceiptId = itemText(signedReceipt?.receipt_id) ?? itemText(data.receipt_id);
      const sameReceipt = !orderReceiptId || !publicReceiptId || orderReceiptId === publicReceiptId;
      const proofNetwork = itemText(publicProof?.network);
      if (
        signedReceipt?.signed === true &&
        (!signature ||
          !sameReceipt ||
          (orderNetwork && proofNetwork && orderNetwork !== proofNetwork))
      ) {
        warn("Signed receipt data is missing or does not match the order");
      }
      if (
        signedReceipt?.signed === true &&
        signature &&
        sameReceipt &&
        (!orderNetwork || !proofNetwork || orderNetwork === proofNetwork)
      ) {
        // Keep the merchant's original signed objects unchanged for exports and verification.
        result = {
          ...result,
          public_signed_receipt: {
            signature,
            receipt_id: publicReceiptId,
            key_id: itemText(signedReceipt.key_id) ?? itemText(publicProof?.key_id),
            receipt_url: itemText(signedReceipt.receipt_url),
            proof: publicProof,
          },
        };
      }
    }

    if (!missingItems) return result;
    if (!hasLineItems(data.line_items)) {
      warn("HTTP " + response.status + ": receipt has no line items");
      return result;
    }
    const publicItems = data.line_items.map(asRecord).filter((item): item is Record<string, unknown> => item !== null);
    // The gateway substitutes this label when the session has no item name.
    const publicName = (item: Record<string, unknown> | undefined): string | null => {
      return item ? orderItemName(detailedItemName(item)) : null;
    };

    if (hasLineItems(own)) {
      const items = own.map((item, index) => {
        const rec = asRecord(item);
        if (!rec || ownName(rec)) return item;
        const name = publicName(publicItems[index]);
        return name ? { ...rec, name } : item;
      });
      return { ...result, line_items: items as PayOrder["line_items"] };
    }
    if (publicItems.length === 1) {
      const name = publicName(publicItems[0]);
      return name ? { ...result, item_name: name } : result;
    }
    if (publicItems.some((item) => publicName(item))) {
      return {
        ...result,
        line_items: publicItems.map((item) => ({ ...item, name: publicName(item) ?? "Payment" })) as unknown as PayOrder["line_items"],
      };
    }
    return result;
  } catch (error) {
    // JSON parser errors can quote the response body, which may contain signatures or personal data.
    const message = parsing
      ? "Invalid JSON response"
      : error instanceof Error
        ? error.message
        : "Unknown error";
    warn(
      message
        .replace(/https?:\/\/\S+/gi, "[redacted]")
        .replace(/\/api\/\S+/gi, "[redacted]")
        .replace(/\bbearer\s+\S+/gi, "[redacted]")
        .replace(/[^\s@]+@[^\s@]+/g, "[redacted]")
        .replace(/pay_[0-9a-f]{32}/gi, "[redacted]")
        .replace(/[A-Za-z0-9_+/=.-]{32,}/g, "[redacted]")
        .slice(0, 200),
    );
    // Keep the dashboard order and its existing fallback when the public receipt is unavailable.
  }
  return order;
}

export function isOrderSettled(order: PayOrder | null | undefined): boolean {
  if (!order) return false;
  const recon = String(order.reconciliation_status ?? "").toLowerCase();
  const st = String(order.status ?? "").toLowerCase();
  return (
    recon === "kas_confirmed" ||
    recon === "stablecoin_settled" ||
    recon === "reconciled" ||
    st === "settled" ||
    st === "confirmed"
  );
}

/**
 * RFC 4180 CSV cell encoder with spreadsheet formula injection neutralization.
 * Prefixes values starting with =, +, -, @, tab, or CR with a single quote, including when the
 * formula is hidden behind leading whitespace or invisible format/control characters (ZWSP, BOM, ...).
 */
export function escapeCsvCell(value: unknown): string {
  if (value === null || value === undefined) return "";
  let str = String(value);
  const visible = str.replace(/^[\s\u0000-\u001f\u007f-\u009f\u180e\u200b-\u200f\u2028\u2029\u2060-\u2064\ufeff]+/u, "");
  if (/^[=+\-@\t\r]/.test(str) || /^[=+\-@]/.test(visible)) {
    str = "'" + str;
  }
  if (/[",\n\r]/.test(str)) {
    return '"' + str.replace(/"/g, '""') + '"';
  }
  return str;
}

/** Exact 25 column schema and order of the gateway buyer tax receipt CSV (GET /v1/pay/receipts/{session_id}/csv). */
export const RECEIPT_CSV_HEADERS = [
  "session_id",
  "order_id",
  "invoice_id",
  "receipt_id",
  "merchant_name",
  "network",
  "settled_at_utc",
  "item_name",
  "sku",
  "quantity",
  "unit_price_usd",
  "line_total_usd",
  "order_total_usd",
  "kas_amount",
  "locked_kas_usd_rate",
  "rate_locked_at_utc",
  "kaspa_input_txid",
  "kaspa_explorer_url",
  "payout_asset",
  "payout_chain",
  "payout_tx_hash",
  "payout_explorer_url",
  "bip340_key_id",
  "bip340_signature",
  "keys_verification_url",
] as const;

/** Builds an RFC 4180 formula-safe CSV fallback for demo/offline tax receipt downloads. */
export function buildBuyerTaxReceiptCsv(receipt: BuyerTaxReceipt): string {
  const items: BuyerReceiptLineItem[] =
    receipt.line_items.length > 0
      ? receipt.line_items
      : [
          {
            name: receipt.merchant_name,
            quantity: 1,
            unit_price_usd: receipt.amount_usd ?? "0.00",
            total_usd: receipt.amount_usd ?? "0.00",
            sku: null,
          },
        ];

  const rows: string[] = [RECEIPT_CSV_HEADERS.join(",")];
  const signed = receipt.signed_receipt;
  for (const item of items) {
    const cells: unknown[] = [
      receipt.session_id,
      receipt.order_id ?? "",
      receipt.invoice_id ?? "",
      receipt.receipt_id ?? "",
      receipt.merchant_name,
      receipt.network,
      receipt.settled_at ?? "",
      item.name,
      item.sku ?? "",
      item.quantity,
      item.unit_price_usd,
      item.total_usd,
      receipt.amount_usd ?? "",
      receiptCsvKas(receipt.kas_amount, receipt.gross_sompi),
      receipt.kas_usd_rate ?? "",
      receipt.rate_locked_at ?? "",
      receipt.kaspa_input_tx?.txid ?? "",
      receipt.kaspa_input_tx?.explorer_url ?? "",
      receipt.payout_tx?.asset ?? "",
      receipt.payout_tx?.chain ?? "",
      receipt.payout_tx?.tx_hash ?? "",
      receipt.payout_tx?.explorer_url ?? "",
      signed.signed ? signed.key_id ?? "" : "",
      signed.signed ? signed.signature ?? "" : "",
      signed.keys_url ?? "",
    ];
    rows.push(cells.map(escapeCsvCell).join(","));
  }
  return rows.join("\r\n") + "\r\n";
}

export function receiptCsvFilename(sessionId: string): string {
  const safe = isValidPaySessionId(sessionId) ? sessionId : "receipt";
  return "kasgate-tax-receipt-" + safe + ".csv";
}

/** Triggers a browser CSV download from /api/pay/receipts/{sessionId}/csv with formula-safe client fallback. */
export async function downloadBuyerTaxReceiptCsv(receipt: BuyerTaxReceipt): Promise<void> {
  const filename = receiptCsvFilename(receipt.session_id);
  let csvText: string | null = null;
  if (isValidPaySessionId(receipt.session_id)) {
    try {
      const response = await fetch("/api/pay/receipts/" + encodeURIComponent(receipt.session_id) + "/csv", {
        cache: "no-store",
        headers: { Accept: "text/csv" },
      });
      if (response.ok) {
        const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
        const text = await response.text();
        if (text.trim().length > 0 && (contentType.includes("text/csv") || contentType.includes("text/plain") || !text.trim().startsWith("{"))) {
          csvText = normalizeBuyerTaxReceiptCsv(text);
        }
      }
    } catch {
      csvText = null;
    }
  }
  const finalCsv = csvText ?? buildBuyerTaxReceiptCsv(receipt);
  const blob = new Blob([finalCsv], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
