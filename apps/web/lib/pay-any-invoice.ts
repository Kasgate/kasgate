/**
 * Pay any invoice with KAS: pure helpers for the standalone buyer page at /pay-any-invoice.
 * Field names mirror the gateway schemas for /v1/invoice-swaps (config, quotes, payments).
 */
import { SWAP_SPREAD_LABEL } from "./fee-preview";

export const PAY_ANY_INVOICE_PATH = "/pay-any-invoice";
export const INVOICE_SWAPS_API_PATH = "/v1/invoice-swaps";

export const NOT_AVAILABLE_TITLE = "Pay any invoice with KAS is not available yet";
export const NOT_AVAILABLE_BODY =
  "This page is not open on this network yet. Please check back later. Existing KasGate checkouts work as usual.";

export const SIMULATED_LABEL = "Simulated";
export const SIMULATED_NOTICE = "This is a test payment. No real money will be sent to the store.";

export const PARTNER_DISCLOSURE =
  "Our swap partner will send the exact amount directly to the store. KasGate never holds your funds.";
export const DELIVERY_NOTICE = "Delivery usually takes about three minutes. Send KAS before the timer ends.";
export const INCLUDED_COSTS_NOTICE = "The quoted amount includes our swap partner's conversion and network costs.";
export const REFUND_NOTICE =
  "If the swap cannot be completed, our swap partner may return your KAS. A refund fee may apply.";
export const REFUND_VERIFIED_NOTICE =
  "A refund counts as complete only after the KAS refund transaction is verified. The amount returned is shown here.";
export const DELAYED_NOTICE = "Your payment is taking longer than usual. Please do not send another payment.";
export const REVIEW_NOTICE =
  "This payment is under review by our swap partner. You may be asked to verify details with them. KasGate cannot override this review.";
export const WRONG_ADDRESS_NOTICE =
  "Check the store address carefully. Once the store receives the payment, it cannot be reversed.";
export const REFUND_ADDRESS_WARNING =
  "Use a wallet you control for refunds. Do not use an exchange deposit address.";
export const OUTREACH_OPT_IN_LABEL = "Share this store's website with KasGate so we can invite the store to join.";
export const KASPA_FEE_NOTICE = "Your wallet pays the Kaspa network fee separately, at cost.";
export const NO_KASGATE_FEE_NOTICE = "KasGate adds no fee to this payment.";

/** The Swap spread note exactly as published on /legal/fees. */
export const SWAP_SPREAD_NOTE =
  "Stablecoin (USDC / USDT) payouts only, via our swap liquidity partner. The spread is inside the swap deposit. The locked fixed rate quote includes conversion, network and swap liquidity partner costs, and the exact KAS sent and the exact stablecoin received are shown before you confirm.";
export { SWAP_SPREAD_LABEL };

export type InvoiceChain = "base" | "bnb" | "solana";
export type InvoiceAsset = "USDC" | "USDT";

export interface InvoiceRail {
  rail: string;
  chain: InvoiceChain;
  asset: InvoiceAsset;
  decimals: number;
}

export interface InvoiceSwapConfig {
  enabled: boolean;
  kill_switch_active: boolean;
  simulated: boolean;
  network: string;
  rails: InvoiceRail[];
  limits: {
    min_payment_usd: string;
    min_payment_usd_exclusive: boolean;
    max_payment_usd: string;
    min_deposit_kas: string | null;
    min_invoice_ttl_seconds: number;
    max_quote_ttl_seconds: number;
    send_close_buffer_seconds: number;
    platform_fee_bps: number;
  };
}

export type InvoiceSwapStatus =
  | "creating"
  | "awaiting_payment"
  | "confirming"
  | "exchanging"
  | "sending"
  | "delivered"
  | "refund_pending"
  | "refunded"
  | "needs_review"
  | "expired"
  | "cancelled";

export interface InvoiceQuote {
  quote_id: string;
  rail: string;
  chain: InvoiceChain;
  asset: InvoiceAsset;
  recipient_address: string;
  output_amount: string;
  refund_address: string;
  deposit_amount_kas: string;
  platform_fee_kas: string;
  total_buyer_kas: string;
  total_buyer_sompi: number;
  spread_bps: number;
  quote_expires_at: string;
  send_expires_at: string;
  invoice_expires_at: string;
  simulated: boolean;
  duplicate_warning: boolean;
  disclosure: string;
}

export interface InvoicePayment {
  payment_id: string;
  quote_id: string;
  rail: string;
  chain: InvoiceChain;
  asset: InvoiceAsset;
  recipient_address: string;
  output_amount: string;
  refund_address: string;
  deposit_address: string | null;
  deposit_amount_kas: string;
  total_buyer_kas: string;
  total_buyer_sompi: number;
  spread_bps: number;
  status: InvoiceSwapStatus;
  late_delivery: boolean;
  excess_payout: boolean;
  delayed: boolean;
  buyer_kas_txid: string | null;
  payout_tx_hash: string | null;
  refund_txid: string | null;
  refund_amount_kas: string | null;
  quote_expires_at: string;
  send_expires_at: string;
  invoice_expires_at: string;
  unpaid_expires_at: string;
  simulated: boolean;
  error_message: string | null;
}

export const TEST_SCENARIOS = [
  "success",
  "expired",
  "underpaid",
  "overpaid",
  "refunded",
  "stuck",
  "compliance",
  "late_delivery",
] as const;
export type TestScenario = (typeof TEST_SCENARIOS)[number];

const CHAINS: readonly string[] = ["base", "bnb", "solana"];
const ASSETS: readonly string[] = ["USDC", "USDT"];
const STATUSES: readonly string[] = [
  "creating",
  "awaiting_payment",
  "confirming",
  "exchanging",
  "sending",
  "delivered",
  "refund_pending",
  "refunded",
  "needs_review",
  "expired",
  "cancelled",
];

type Rec = Record<string, unknown>;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);
function limitAmount(v: unknown): string | null {
  return typeof v === "string" && /^[0-9]+(?:[.][0-9]+)?$/.test(v) ? v : null;
}
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** Parses GET /v1/invoice-swaps/config. Returns null when the shape is not what the gateway documents. */
export function parseInvoiceSwapConfig(raw: unknown): InvoiceSwapConfig | null {
  if (!isRec(raw) || typeof raw.enabled !== "boolean") return null;
  const railsRaw = Array.isArray(raw.rails) ? raw.rails : [];
  const rails: InvoiceRail[] = [];
  for (const r of railsRaw) {
    if (!isRec(r)) continue;
    const chain = str(r.chain);
    const asset = str(r.asset);
    const rail = str(r.rail);
    const decimals = num(r.decimals);
    // Launch rails only: the four existing stablecoin rails.
    if (!rail || !chain || !asset || decimals === null || !CHAINS.includes(chain) || !ASSETS.includes(asset)) continue;
    rails.push({ rail, chain: chain as InvoiceChain, asset: asset as InvoiceAsset, decimals });
  }
  const limits = isRec(raw.limits) ? raw.limits : {};
  return {
    enabled: raw.enabled,
    kill_switch_active: raw.kill_switch_active === true,
    simulated: raw.simulated === true,
    network: str(raw.network) ?? "",
    rails,
    limits: {
      min_payment_usd: limitAmount(limits.min_payment_usd) ?? "",
      min_payment_usd_exclusive: limits.min_payment_usd_exclusive !== false,
      max_payment_usd: str(limits.max_payment_usd) ?? "",
      min_deposit_kas: limitAmount(limits.min_deposit_kas),
      min_invoice_ttl_seconds: num(limits.min_invoice_ttl_seconds) ?? 240,
      max_quote_ttl_seconds: num(limits.max_quote_ttl_seconds) ?? 900,
      send_close_buffer_seconds: num(limits.send_close_buffer_seconds) ?? 60,
      platform_fee_bps: num(limits.platform_fee_bps) ?? 0,
    },
  };
}

export type PageAvailability = "available" | "unavailable";

/** The page is available only when the gateway config says enabled and the kill switch is off. Anything else fails closed. */
export function pageAvailability(config: InvoiceSwapConfig | null): PageAvailability {
  if (!config) return "unavailable";
  if (!config.enabled || config.kill_switch_active) return "unavailable";
  if (config.rails.length === 0) return "unavailable";
  return "available";
}

function parseChainAsset(r: Rec): { chain: InvoiceChain; asset: InvoiceAsset } | null {
  const chain = str(r.chain);
  const asset = str(r.asset);
  if (!chain || !asset || !CHAINS.includes(chain) || !ASSETS.includes(asset)) return null;
  return { chain: chain as InvoiceChain, asset: asset as InvoiceAsset };
}

export function parseInvoiceQuote(raw: unknown): InvoiceQuote | null {
  if (!isRec(raw)) return null;
  const ca = parseChainAsset(raw);
  const quoteId = str(raw.quote_id);
  const recipient = str(raw.recipient_address);
  const output = str(raw.output_amount);
  const total = str(raw.total_buyer_kas);
  const quoteExp = str(raw.quote_expires_at);
  const sendExp = str(raw.send_expires_at);
  const invoiceExp = str(raw.invoice_expires_at);
  const sompi = num(raw.total_buyer_sompi);
  if (!ca || !quoteId || !recipient || !output || !total || !quoteExp || !sendExp || !invoiceExp || sompi === null) return null;
  return {
    quote_id: quoteId,
    rail: str(raw.rail) ?? "",
    ...ca,
    recipient_address: recipient,
    output_amount: output,
    refund_address: str(raw.refund_address) ?? "",
    deposit_amount_kas: str(raw.deposit_amount_kas) ?? total,
    platform_fee_kas: str(raw.platform_fee_kas) ?? "0",
    total_buyer_kas: total,
    total_buyer_sompi: sompi,
    spread_bps: num(raw.spread_bps) ?? 0,
    quote_expires_at: quoteExp,
    send_expires_at: sendExp,
    invoice_expires_at: invoiceExp,
    simulated: raw.simulated === true,
    duplicate_warning: raw.duplicate_warning === true,
    disclosure: str(raw.disclosure) ?? PARTNER_DISCLOSURE,
  };
}

export function parseInvoicePayment(raw: unknown): InvoicePayment | null {
  if (!isRec(raw)) return null;
  const ca = parseChainAsset(raw);
  const paymentId = str(raw.payment_id);
  const status = str(raw.status);
  const recipient = str(raw.recipient_address);
  const output = str(raw.output_amount);
  const total = str(raw.total_buyer_kas);
  if (!ca || !paymentId || !status || !STATUSES.includes(status) || !recipient || !output || !total) return null;
  return {
    payment_id: paymentId,
    quote_id: str(raw.quote_id) ?? "",
    rail: str(raw.rail) ?? "",
    ...ca,
    recipient_address: recipient,
    output_amount: output,
    refund_address: str(raw.refund_address) ?? "",
    deposit_address: str(raw.deposit_address),
    deposit_amount_kas: str(raw.deposit_amount_kas) ?? total,
    total_buyer_kas: total,
    total_buyer_sompi: num(raw.total_buyer_sompi) ?? 0,
    spread_bps: num(raw.spread_bps) ?? 0,
    status: status as InvoiceSwapStatus,
    late_delivery: raw.late_delivery === true,
    excess_payout: raw.excess_payout === true,
    delayed: raw.delayed === true,
    buyer_kas_txid: str(raw.buyer_kas_txid),
    payout_tx_hash: str(raw.payout_tx_hash),
    refund_txid: str(raw.refund_txid),
    refund_amount_kas: str(raw.refund_amount_kas),
    quote_expires_at: str(raw.quote_expires_at) ?? "",
    send_expires_at: str(raw.send_expires_at) ?? "",
    invoice_expires_at: str(raw.invoice_expires_at) ?? "",
    unpaid_expires_at: str(raw.unpaid_expires_at) ?? "",
    simulated: raw.simulated === true,
    error_message: str(raw.error_message),
  };
}

export function chainLabel(chain: string): string {
  if (chain === "base") return "Base";
  if (chain === "bnb") return "BNB Smart Chain";
  if (chain === "solana") return "Solana";
  return chain;
}

export function railLabel(rail: { chain: string; asset: string }): string {
  return rail.asset + " on " + chainLabel(rail.chain);
}

export interface FeePreviewLine {
  label: string;
  value: string;
  note?: string;
}

/**
 * Fee preview for a quote. The Swap spread is shown as an included cost, as /legal/fees describes it.
 * No KasGate fee line is added: the gateway reports platform_fee_kas as 0 for this feature.
 */
export function feePreviewLines(quote: {
  output_amount: string;
  asset: string;
  chain: string;
  total_buyer_kas: string;
  spread_bps: number;
}): FeePreviewLine[] {
  return [
    { label: "Store receives", value: quote.output_amount + " " + quote.asset + " on " + chainLabel(quote.chain) },
    { label: "You send", value: quote.total_buyer_kas + " KAS" },
    {
      label: SWAP_SPREAD_LABEL,
      value: "Included in the KAS amount (" + formatBps(quote.spread_bps) + ")",
      note: SWAP_SPREAD_NOTE,
    },
  ];
}

export function formatBps(bps: number): string {
  if (!Number.isFinite(bps) || bps < 0) return "0%";
  const pct = bps / 100;
  return (Number.isInteger(pct) ? String(pct) : pct.toFixed(2).replace(/0$/, "")) + "%";
}

export interface QuoteRequestInput {
  chain: string;
  asset: string;
  recipient_address: string;
  amount: string;
  invoice_expires_at: string;
  refund_address: string;
  invoice_reference?: string;
  test_scenario?: string;
}

/** Body for POST /v1/invoice-swaps/quotes. test_scenario is only sent in simulated mode. */
export function buildQuoteRequest(input: QuoteRequestInput, simulated: boolean): Record<string, string> {
  const body: Record<string, string> = {
    chain: input.chain,
    asset: input.asset,
    recipient_address: input.recipient_address.trim(),
    amount: input.amount.trim(),
    invoice_expires_at: input.invoice_expires_at,
    refund_address: input.refund_address.trim(),
    source: "web",
  };
  const ref = input.invoice_reference?.trim();
  if (ref) body.invoice_reference = ref;
  if (simulated && input.test_scenario && (TEST_SCENARIOS as readonly string[]).includes(input.test_scenario)) {
    body.test_scenario = input.test_scenario;
  }
  return body;
}

export interface PaymentRequestBody {
  quote_id: string;
  max_total_kas: string;
  confirmed: true;
  outreach_opt_in: boolean;
  store_domain?: string;
}

/**
 * Body for POST /v1/invoice-swaps/payments. The opt in defaults to false. The store domain is sent
 * only when the buyer opted in, and only as a bare public domain.
 */
export function buildPaymentRequest(
  quote: { quote_id: string; total_buyer_kas: string },
  optIn: boolean,
  storeDomain: string,
): PaymentRequestBody {
  const body: PaymentRequestBody = {
    quote_id: quote.quote_id,
    max_total_kas: quote.total_buyer_kas,
    confirmed: true,
    outreach_opt_in: optIn === true,
  };
  if (optIn === true) {
    const domain = normalizeStoreDomain(storeDomain);
    if (domain) body.store_domain = domain;
  }
  return body;
}

/** Reduces user input such as "https://shop.example.com/" to a bare domain, or null when it is not one. */
export function normalizeStoreDomain(raw: string): string | null {
  let text = raw.trim().toLowerCase();
  if (!text) return null;
  text = text.replace(/^https?:\/\//, "").replace(/\/$/, "");
  if (!/^[a-z0-9.-]+$/.test(text) || !text.includes(".") || text.length > 253) return null;
  const labels = text.split(".");
  if (labels.some((l) => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(l))) return null;
  if (/^[0-9.]+$/.test(text)) return null;
  return text;
}

/** Converts a datetime-local input value (local time) to an ISO string with offset, or null. */
export function localInputToIso(value: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(value)) return null;
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
}

/** Default invoice expiry for the form: now plus the given minutes, as a datetime-local value. */
export function defaultInvoiceExpiryInput(nowMs: number, minutes = 30): string {
  const d = new Date(nowMs + minutes * 60_000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes())
  );
}

export interface InvoiceUriFields {
  chain?: InvoiceChain;
  asset?: InvoiceAsset;
  recipient_address?: string;
  amount?: string;
}

const BASE_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913";
const BASE_USDT = "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2";
const SOLANA_USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB";

/**
 * Reads an EIP-681 or Solana Pay URI pasted by the buyer. Nothing is fetched from a server.
 * Returns null when the text is not a supported invoice URI.
 */
export function parseInvoiceUri(text: string): InvoiceUriFields | null {
  const t = text.trim();
  if (/^ethereum:/i.test(t)) {
    const m = /^ethereum:([^@/?]+)(?:@(\d+))?(\/transfer)?(?:\?(.*))?$/i.exec(t);
    if (!m) return null;
    const chainId = m[2];
    if (chainId !== undefined && chainId !== "8453") return null;
    const params = new URLSearchParams(m[4] ?? "");
    if (m[3]) {
      const token = (m[1] ?? "").toLowerCase();
      const to = params.get("address") ?? "";
      if (!/^0x[0-9a-fA-F]{40}$/.test(to)) return null;
      const asset: InvoiceAsset | undefined = token === BASE_USDC ? "USDC" : token === BASE_USDT ? "USDT" : undefined;
      const raw = params.get("uint256");
      const out: InvoiceUriFields = { chain: "base", recipient_address: to };
      if (asset) out.asset = asset;
      const decimals = asset === "USDT" || asset === "USDC" ? 6 : null;
      if (raw && decimals !== null && /^\d+$/.test(raw)) out.amount = atomicToDecimal(raw, decimals);
      return out;
    }
    return null;
  }
  if (/^solana:/i.test(t)) {
    const m = /^solana:([^?]+)(?:\?(.*))?$/i.exec(t);
    if (!m) return null;
    const to = m[1] ?? "";
    if (!/^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(to)) return null;
    const params = new URLSearchParams(m[2] ?? "");
    const out: InvoiceUriFields = { chain: "solana", recipient_address: to };
    const mint = params.get("spl-token");
    if (mint === SOLANA_USDT_MINT) out.asset = "USDT";
    const amount = params.get("amount");
    if (amount && /^\d+(\.\d+)?$/.test(amount)) out.amount = amount;
    return out;
  }
  return null;
}

export function atomicToDecimal(atomic: string, decimals: number): string {
  const padded = atomic.padStart(decimals + 1, "0");
  const whole = padded.slice(0, padded.length - decimals);
  const frac = padded.slice(padded.length - decimals).replace(/0+$/, "");
  return frac ? whole + "." + frac : whole;
}

/** Seconds left until an ISO time, never below zero. */
export function secondsUntil(iso: string, nowMs: number): number {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return 0;
  return Math.max(0, Math.floor((t - nowMs) / 1000));
}

/** "4:05" style countdown text. */
export function formatCountdown(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const m = Math.floor(s / 60);
  return m + ":" + String(s % 60).padStart(2, "0");
}

export function expiryText(sendSecondsLeft: number, quoteSecondsLeft: number): string {
  if (sendSecondsLeft > 0) {
    return (
      "Send KAS within " + formatCountdown(sendSecondsLeft) + ". This quote expires in " + formatCountdown(quoteSecondsLeft) + "."
    );
  }
  if (quoteSecondsLeft > 0) {
    return "Sending is closed for this quote. The quote expires in " + formatCountdown(quoteSecondsLeft) + ". Get a new quote to continue.";
  }
  return "This quote has expired. Get a new quote to continue.";
}

export const STATUS_LABELS: Record<InvoiceSwapStatus, string> = {
  creating: "Preparing payment details",
  awaiting_payment: "Waiting for your KAS",
  confirming: "KAS received, confirming",
  exchanging: "Converting to the store's stablecoin",
  sending: "Sending to the store",
  delivered: "Delivered to the store",
  refund_pending: "Refund in progress",
  refunded: "Refunded",
  needs_review: "Under review",
  expired: "Expired",
  cancelled: "Cancelled",
};

export function statusLabel(status: InvoiceSwapStatus): string {
  return STATUS_LABELS[status] ?? status;
}

export function isTerminalStatus(status: InvoiceSwapStatus): boolean {
  return status === "delivered" || status === "refunded" || status === "expired" || status === "cancelled";
}

const ERROR_TEXT: Record<string, string> = {
  unsupported_asset: "That chain and asset are not supported. Choose one of the listed options.",
  invoice_expiring: "The invoice expires too soon. It needs at least four minutes left to pay safely.",
  quote_expired: "This quote has expired. Get a new quote to continue.",
  duplicate_invoice: "This invoice already has a payment in progress.",
  amount_out_of_range: "That amount is outside the allowed range for this payment.",
  price_guard: "Live pricing is temporarily unavailable. Please try again shortly.",
  payment_unavailable: "Pay any invoice with KAS is not available right now.",
  rate_limited: "Too many requests. Please wait a moment and try again.",
};

/** Payment limits from the public configuration. No fallback amounts are invented when a value is missing. */
export function invoiceLimitsText(limits: InvoiceSwapConfig["limits"] | null | undefined): string | undefined {
  if (!limits) return undefined;
  const minimum = limitAmount(limits.min_payment_usd);
  const maximum = limitAmount(limits.max_payment_usd);
  const parts: string[] = [];
  if (minimum !== null && maximum !== null) {
    parts.push(
      limits.min_payment_usd_exclusive
        ? "The invoice amount must be greater than $" + minimum + " and no more than $" + maximum + "."
        : "The invoice amount must be at least $" + minimum + " and no more than $" + maximum + ".",
    );
  } else if (maximum !== null) {
    parts.push("The invoice amount must be no more than $" + maximum + ".");
  }
  const kas = limitAmount(limits.min_deposit_kas);
  if (kas !== null) {
    parts.push("The KAS deposit must be at least " + kas + " KAS.");
  } else if (minimum !== null && maximum !== null) {
    parts.push("Additional KAS deposit limits depend on the quote.");
  }
  return parts.length ? parts.join(" ") : undefined;
}

/** Buyer friendly message for a gateway error body {error, message}. Gateway messages are shown as plain text only. */
export function errorText(status: number, body: unknown): string {
  if (isRec(body)) {
    const code = str(body.error);
    if (code === "amount_out_of_range" && isRec(body.detail)) {
      const message = str(body.message);
      if (message && limitAmount(body.detail.min_payment_usd) !== null && limitAmount(body.detail.max_payment_usd) !== null) {
        return message.slice(0, 600);
      }
    }
    if (code && ERROR_TEXT[code]) return ERROR_TEXT[code];
    const message = str(body.message);
    if (message && code !== "invalid_request") return message.slice(0, 300);
    if (message) return message.slice(0, 300);
  }
  if (status === 429) return ERROR_TEXT.rate_limited!;
  return "Something went wrong. Please try again.";
}

/** Random hex string for the Idempotency-Key and X-Payment-Secret headers. */
export function randomHex(bytes = 32): string {
  const buf = new Uint8Array(bytes);
  globalThis.crypto.getRandomValues(buf);
  return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
}

export const TRACKING_STORAGE_KEY = "kasgate.pay-any-invoice.tracking";

export interface TrackingHandle {
  payment_id: string;
  secret: string;
}

export function parseTrackingHandle(raw: string | null): TrackingHandle | null {
  if (!raw) return null;
  try {
    const v: unknown = JSON.parse(raw);
    if (!isRec(v)) return null;
    const id = str(v.payment_id);
    const secret = str(v.secret);
    if (!id || !secret || !/^[0-9a-f-]{36}$/i.test(id) || secret.length < 32) return null;
    return { payment_id: id, secret };
  } catch {
    return null;
  }
}
