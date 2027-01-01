/**
 * KasGate Pay non-custodial stablecoin checkout (Wave 4C, Kaspa testnet-10): shared rail definitions, strict request
 * validators and response parsers for the gateway's merchant-authenticated /v1/pay/stablecoin/* contract
 * (apps/gateway/app/pay_routes.py + schemas.py), the atomic 2-output breakdown and the swap lifecycle mapping.
 *
 * Buyer pays all: ONE Kaspa transaction carries Output 1 (swap_input_sompi to the swap provider's deposit address) and
 * Output 2 (the protocol fee max(0.75%, 0.2 KAS) to the KasGate treasury; no Output 2 at 0%). The merchant receives exactly the invoice
 * amount S in USDC (Base) or USDT (TRC20). KasGate never holds either output.
 */
import { isEvmAddress, isKaspaAddressForNetwork, isSolanaAddress, isTronAddress, isValidSessionId, KASGATE_PAY_NETWORK, type Check } from "./kasgate-pay";
import type { KaspaNetwork } from "./types";

const SC_IS_MAINNET = KASGATE_PAY_NETWORK === "kaspa:mainnet";
const SC_NET_NAME = SC_IS_MAINNET ? "Kaspa mainnet" : "Kaspa testnet-10";
const SC_HRP = SC_IS_MAINNET ? "kaspa" : "kaspatest";
/** A Kaspa address of this deployment's Pay network, lower-cased input expected. */
function isPayKaspaAddress(value: string, network: KaspaNetwork = KASGATE_PAY_NETWORK): boolean {
  return isKaspaAddressForNetwork(value, network);
}

function ok<T>(value: T): Check<T> {
  return { ok: true, value };
}
function fail<T>(error: string): Check<T> {
  return { ok: false, error };
}

export const SOMPI_PER_KAS = 100_000_000n;
/** Gateway defaults (KasGate Pay 0.75 % / 0.2 KAS minimum); the live config overrides them (0 bps on the testnet-10 launch tier). */
export const DEFAULT_PROTOCOL_FEE_BPS = 75;
/** The swap spread is bounded by a 2 % buffer and shown as its own line (inside Output 1). */
export const SWAP_SPREAD_BUFFER_BPS = 200;
export const DEFAULT_PROTOCOL_FEE_MIN_SOMPI = 20_000_000n;

/** Stablecoin limits (config.py swap_beta_*): per checkout, per merchant per day, global per day (USD). */
export const BETA_CAPS = { checkoutUsd: "250", merchantDailyUsd: "2500", globalDailyUsd: "10000" } as const;
export interface BetaCaps {
  checkoutUsd: string;
  merchantDailyUsd: string;
  globalDailyUsd: string;
}

/** Gateway StablecoinRailName. */
export type StablecoinRailName = "base:usdc" | "base:usdt" | "bnb:usdt" | "solana:usdt" | "tron:usdt";
export const STABLECOIN_RAIL_NAMES: readonly StablecoinRailName[] = ["base:usdc", "base:usdt", "bnb:usdt", "solana:usdt", "tron:usdt"];
/** Checkout rail selector: Direct KAS (the regular KAS checkout) or one of the two stablecoin rails. */
export type CheckoutRailId = "direct:kas" | StablecoinRailName;

export interface CheckoutRail {
  id: CheckoutRailId;
  label: string;
  short: string;
  asset: "KAS" | "USDC" | "USDT";
  chain: string;
  stablecoin: boolean;
  payoutHint: string;
}

/** Every rail a settlement may carry, including the retired tron:usdt (so historical settlements still display). */
export const CHECKOUT_RAILS: readonly CheckoutRail[] = [
  { id: "direct:kas", label: "Direct KAS", short: "KAS", asset: "KAS", chain: SC_NET_NAME, stablecoin: false, payoutHint: SC_HRP + ":… address" },
  { id: "base:usdc", label: "USDC on Base", short: "USDC", asset: "USDC", chain: "Base", stablecoin: true, payoutHint: "0x followed by 40 hex characters" },
  { id: "base:usdt", label: "USDT on Base", short: "USDT", asset: "USDT", chain: "Base", stablecoin: true, payoutHint: "0x followed by 40 hex characters" },
  { id: "bnb:usdt", label: "USDT on BNB Smart Chain", short: "USDT", asset: "USDT", chain: "BNB Smart Chain", stablecoin: true, payoutHint: "0x followed by 40 hex characters" },
  { id: "solana:usdt", label: "USDT on Solana", short: "USDT", asset: "USDT", chain: "Solana", stablecoin: true, payoutHint: "base58 public key, 32 to 44 characters" },
  { id: "tron:usdt", label: "USDT on TRC20 (retired)", short: "USDT", asset: "USDT", chain: "TRON (TRC20)", stablecoin: true, payoutHint: "34-character Base58Check T… address" },
];

/** Rails offered in the dashboard selector: Direct KAS and USDC on Base (tron:usdt is retired). */
export const SELECTABLE_CHECKOUT_RAILS: readonly CheckoutRail[] = CHECKOUT_RAILS.filter((r) => r.id !== "tron:usdt");

/** Mainnet coming-soon stablecoin rails: displayed in the dashboard selector, always disabled and never selectable. None left: USDT on Base is live. */
export interface ComingSoonCheckoutRail {
  id: "base:usdt";
  label: string;
  asset: "USDC" | "USDT";
  chain: string;
}
export const COMING_SOON_CHECKOUT_RAILS: readonly ComingSoonCheckoutRail[] = [];

export function isStablecoinRail(value: unknown): value is StablecoinRailName {
  return typeof value === "string" && (STABLECOIN_RAIL_NAMES as readonly string[]).includes(value);
}
export function isCheckoutRailId(value: unknown): value is CheckoutRailId {
  return value === "direct:kas" || isStablecoinRail(value);
}
export function getCheckoutRail(id: CheckoutRailId): CheckoutRail {
  const rail = CHECKOUT_RAILS.find((r) => r.id === id);
  if (!rail) throw new Error("unknown checkout rail");
  return rail;
}

// Statuses ---------------------------------------------------------------------------------------------------------

/** app.swap.types.SwapOrderStatus. */
export const SWAP_STATUSES = ["created", "waiting", "confirming", "exchanging", "sending", "finished", "failed", "refunded", "expired"] as const;
export type SwapStatus = (typeof SWAP_STATUSES)[number];
export const TERMINAL_SWAP_STATUSES: readonly SwapStatus[] = ["finished", "failed", "refunded", "expired"];
/** The happy-path lifecycle the progress UI shows. */
export const LIFECYCLE_STEPS: readonly { status: SwapStatus; label: string }[] = [
  { status: "waiting", label: "Waiting for payment" },
  { status: "confirming", label: "Confirming on Kaspa" },
  { status: "exchanging", label: "Exchanging" },
  { status: "sending", label: "Sending payout" },
  { status: "finished", label: "Finished" },
];
/** Provider statuses that the gateway maps to "confirming" but that mean a KYC / AML review hold (http_common.py). */
export const HOLD_PROVIDER_STATUSES: readonly string[] = ["verifying", "hold"];

export function isSwapStatus(value: unknown): value is SwapStatus {
  return typeof value === "string" && (SWAP_STATUSES as readonly string[]).includes(value);
}

export type StatusTone = "neutral" | "progress" | "hold" | "success" | "danger" | "warning";
export interface SwapStatusView {
  status: SwapStatus;
  /** 0-based index into LIFECYCLE_STEPS of the step in progress (5 = all done); -1 for an off-path terminal state. */
  step: number;
  hold: boolean;
  terminal: boolean;
  tone: StatusTone;
  title: string;
  detail: string;
}

/** Maps the settlement's status + raw provider_status onto what the buyer / merchant sees. */
export function describeSwapStatus(status: unknown, providerStatus?: unknown): SwapStatusView {
  const s: SwapStatus = isSwapStatus(status) ? status : "waiting";
  const raw = typeof providerStatus === "string" ? providerStatus.trim().toLowerCase() : "";
  const hold = s === "confirming" && HOLD_PROVIDER_STATUSES.includes(raw);
  const base = { status: s, hold, terminal: TERMINAL_SWAP_STATUSES.includes(s) };
  if (hold) {
    return { ...base, step: 1, tone: "hold", title: "Verification hold (KYC/AML review)", detail: "The swap provider is reviewing this payment. Funds stay with the provider until the review clears; if it does not, the KAS is refunded to the buyer-owned refund address. No action is needed right now." };
  }
  switch (s) {
    case "created":
    case "waiting":
      return { ...base, step: 0, tone: "neutral", title: "Waiting for the buyer's payment", detail: "Send ONE testnet-10 transaction with both outputs before the quote expires." };
    case "confirming":
      return { ...base, step: 1, tone: "progress", title: "Confirming on Kaspa", detail: "The buyer's transaction was found and both outputs are being confirmed." };
    case "exchanging":
      return { ...base, step: 2, tone: "progress", title: "Exchanging KAS", detail: "The swap provider is exchanging the deposit at the fixed rate." };
    case "sending":
      return { ...base, step: 3, tone: "progress", title: "Sending the merchant payout", detail: "The stablecoin payout is on its way to the merchant's address." };
    case "finished":
      return { ...base, step: 5, tone: "success", title: "Finished", detail: "The merchant received the exact invoice amount. All three settlement hashes are recorded." };
    case "refunded":
      return { ...base, step: -1, tone: "warning", title: "Refunded to the buyer", detail: "The swap did not complete, so the provider returned the KAS to the buyer-owned refund address. The protocol fee output is not part of the swap refund." };
    case "expired":
      return { ...base, step: -1, tone: "warning", title: "Quote expired", detail: "No valid payment arrived before the fixed-rate quote expired. Start a new checkout for a fresh quote; do not pay this one." };
    case "failed":
      return { ...base, step: -1, tone: "danger", title: "Settlement failed", detail: "The swap could not be completed. Any deposit the provider received is refunded to the buyer-owned refund address." };
  }
}

// Amounts ----------------------------------------------------------------------------------------------------------

const SOMPI_RE = /^(0|[1-9][0-9]{0,18})$/;
/** Sompi from a JSON integer or an exact decimal string (parseGatewayJson keeps *_sompi as strings); null otherwise. */
export function toSompi(value: unknown): bigint | null {
  if (typeof value === "bigint") return value >= 0n ? value : null;
  if (typeof value === "number") return Number.isSafeInteger(value) && value >= 0 ? BigInt(value) : null;
  if (typeof value === "string" && SOMPI_RE.test(value)) return BigInt(value);
  return null;
}

/** Sompi as fixed-point KAS without trailing zeros ("29", "0.2", "1.23456789"). */
export function formatSompiAsKas(sompi: bigint): string {
  const whole = sompi / SOMPI_PER_KAS;
  const frac = (sompi % SOMPI_PER_KAS).toString().padStart(8, "0").replace(/0+$/, "");
  return whole.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (frac ? "." + frac : "");
}
export function formatSompiGrouped(sompi: bigint): string {
  return sompi.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** Output 2: max(ceil(X * bps / 10_000), min) exactly as app.swap.types.protocol_fee_sompi. */
export function protocolFeeSompi(swapInputSompi: bigint, feeBps: number = DEFAULT_PROTOCOL_FEE_BPS, feeMinSompi: bigint = DEFAULT_PROTOCOL_FEE_MIN_SOMPI): bigint {
  if (swapInputSompi <= 0n) throw new Error("swap_input_sompi must be positive");
  if (!Number.isInteger(feeBps) || feeBps < 0) throw new Error("fee bps must be a non-negative integer");
  if (feeBps === 0) return 0n; // launch tier: no fee and no Output 2, not the minimum
  const pct = (swapInputSompi * BigInt(feeBps) + 9_999n) / 10_000n;
  return pct >= feeMinSompi ? pct : 0n; // waived below the minimum (under 26.67 KAS at 0.75 %): no Output 2
}

/** The swap spread inside Output 1, in sompi: floor(X * spread_bps / 10_000) (shown as its own line). */
export function swapSpreadSompi(swapInputSompi: bigint, spreadBps: number): bigint {
  if (swapInputSompi <= 0n || !Number.isInteger(spreadBps) || spreadBps < 0) return 0n;
  return (swapInputSompi * BigInt(spreadBps)) / 10_000n;
}

export interface TwoOutputBreakdown {
  swapInputSompi: bigint;
  protocolFeeSompi: bigint;
  totalSompi: bigint;
  /** True when Output 2 is the 0.2 KAS floor rather than the percentage. */
  feeIsMinimum: boolean;
  /** The figures add up (X + F = total) and F follows the fee rule. */
  consistent: boolean;
  swapInputKas: string;
  protocolFeeKas: string;
  totalKas: string;
}

export function twoOutputBreakdown(
  swapInput: unknown,
  protocolFee: unknown,
  total: unknown,
  feeBps: number = DEFAULT_PROTOCOL_FEE_BPS,
  feeMinSompi: bigint = DEFAULT_PROTOCOL_FEE_MIN_SOMPI,
): TwoOutputBreakdown | null {
  const x = toSompi(swapInput);
  const f = toSompi(protocolFee);
  const t = toSompi(total);
  if (x === null || f === null || t === null || x <= 0n) return null;
  const expected = protocolFeeSompi(x, feeBps, feeMinSompi);
  const pct = (x * BigInt(feeBps) + 9_999n) / 10_000n;
  return {
    swapInputSompi: x,
    protocolFeeSompi: f,
    totalSompi: t,
    feeIsMinimum: pct < feeMinSompi && f === feeMinSompi,
    consistent: x + f === t && f === expected,
    swapInputKas: formatSompiAsKas(x),
    protocolFeeKas: formatSompiAsKas(f),
    totalKas: formatSompiAsKas(t),
  };
}

// USD + caps -------------------------------------------------------------------------------------------------------

/** schemas.STABLECOIN_USD_PATTERN. */
export const STABLECOIN_USD_RE = /^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$/;

function usdToMicros(value: string): bigint | null {
  const m = /^(0|[1-9][0-9]{0,8})(?:\.([0-9]{1,6}))?$/.exec(value.trim());
  if (!m) return null;
  return BigInt(m[1] ?? "0") * 1_000_000n + BigInt((m[2] ?? "").padEnd(6, "0") || "0");
}

/** Null when the amount fits the per-checkout stablecoin limit, else the buyer-facing reason. */
export function checkoutCapError(amountUsd: string, caps: BetaCaps = BETA_CAPS): string | null {
  const amount = usdToMicros(amountUsd);
  const cap = usdToMicros(caps.checkoutUsd);
  if (amount === null || amount <= 0n) return "Enter a positive USD amount.";
  if (cap !== null && amount > cap) return "Stablecoin checkout is capped at $" + caps.checkoutUsd + " per checkout. Pay with Direct KAS instead.";
  return null;
}

export function formatCapUsd(value: string): string {
  const m = /^(\d+)(?:\.(\d+))?$/.exec(value);
  if (!m) return "$" + value;
  const frac = (m[2] ?? "").replace(/0+$/, "");
  return "$" + (m[1] ?? "0").replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (frac ? "." + frac.padEnd(2, "0") : "");
}

export function betaCapsNotice(caps: BetaCaps = BETA_CAPS): string {
  return "Stablecoin limits: " + formatCapUsd(caps.checkoutUsd) + " per checkout, " + formatCapUsd(caps.merchantDailyUsd) + " per merchant per day, " + formatCapUsd(caps.globalDailyUsd) + " global per day.";
}

// Addresses --------------------------------------------------------------------------------------------------------

/** The merchant's payout address for a stablecoin rail (swap/addresses.py validate_payout_address). */
export function validatePayoutAddress(rail: StablecoinRailName, input: unknown): Check<string> {
  if (typeof input !== "string" || input.trim() === "") return fail("The merchant payout address is required.");
  if (input.trim() !== input) return fail("The payout address must not carry surrounding whitespace.");
  if (input.length > 128) return fail("The payout address is too long.");
  if (rail === "base:usdc" || rail === "base:usdt" || rail === "bnb:usdt") {
    const label = rail === "base:usdc" ? "USDC on Base" : rail === "base:usdt" ? "USDT on Base" : "USDT on BNB Smart Chain";
    if (!/^0x[0-9a-fA-F]{40}$/.test(input)) return fail("A " + label + " payout address is 0x followed by 40 hex characters.");
    if (/^0x0{40}$/i.test(input)) return fail("The zero address can never receive a payout.");
    if (!isEvmAddress(input)) return fail("EIP-55 checksum does not match. Paste the address exactly as your wallet shows it.");
    return ok(input);
  }
  if (rail === "solana:usdt") {
    if (!isSolanaAddress(input)) return fail("A USDT on Solana payout address is a 32-byte Base58 Solana public key (32 to 44 characters).");
    return ok(input);
  }
  if (input.length !== 34 || !input.startsWith("T") || !isTronAddress(input)) return fail("A USDT on TRC20 payout address is a 34-character Base58Check T… address with a valid checksum.");
  return ok(input);
}

export const REFUND_ADDRESS_HELP =
  "A " + SC_NET_NAME + " address you own (" + SC_HRP + ":…). If the swap cannot complete, the provider refunds your KAS here. Never enter a KasGate treasury, exchange deposit or merchant address.";

/**
 * The buyer-owned Kaspa refund address (swap/addresses.py validate_refund_address): required, a checksummed
 * kaspatest: address (lower-cased like the gateway), never the KasGate treasury or the swap deposit address.
 */
export function validateBuyerRefundAddress(
  input: unknown,
  opts: { treasuryAddress?: string | null; depositAddress?: string | null; network?: KaspaNetwork } = {},
): Check<string> {
  const network = opts.network ?? KASGATE_PAY_NETWORK;
  const mainnet = network === "kaspa:mainnet";
  if (typeof input !== "string" || input.trim() === "") return fail("Enter your own " + (mainnet ? "Kaspa mainnet" : "Kaspa testnet-10") + " refund address.");
  const value = input.trim().toLowerCase();
  if (value.length > 128) return fail("The refund address is too long.");
  if (!mainnet && value.startsWith("kaspa:")) return fail("Mainnet addresses are not accepted: this checkout runs on Kaspa testnet-10 (kaspatest:…).");
  if (mainnet && value.startsWith("kaspatest:")) return fail("Testnet addresses are not accepted: this checkout runs on Kaspa mainnet (kaspa:…).");
  if (!isPayKaspaAddress(value, network)) return fail("Enter a valid " + (mainnet ? "kaspa:" : "kaspatest:") + " address (checksum verified).");
  if (opts.treasuryAddress && value === opts.treasuryAddress.trim().toLowerCase()) return fail("The refund address must be buyer-owned, never the KasGate treasury.");
  if (opts.depositAddress && value === opts.depositAddress.trim().toLowerCase()) return fail("The refund address must be buyer-owned, never the swap deposit address.");
  return ok(value);
}

// Requests (proxy-side validation; only whitelisted fields are forwarded) ---------------------------------------------

export interface StablecoinQuoteRequest {
  settlement_rail: StablecoinRailName;
  merchant_payout_usd: string;
}
export interface StablecoinSettlementCreate {
  session_id: string;
  settlement_rail: StablecoinRailName;
  merchant_payout_address: string;
  buyer_refund_address: string;
}
export interface StablecoinPaymentSubmit {
  buyer_kas_txid: string;
}

function asObject(body: unknown): Record<string, unknown> | null {
  return body && typeof body === "object" && !Array.isArray(body) ? (body as Record<string, unknown>) : null;
}
function onlyKeys(b: Record<string, unknown>, allowed: readonly string[]): string | null {
  const extra = Object.keys(b).filter((k) => !allowed.includes(k));
  return extra.length ? "Unknown field: " + extra[0]!.slice(0, 40) + "." : null;
}

export function checkQuoteRequest(body: unknown): Check<StablecoinQuoteRequest> {
  const b = asObject(body);
  if (!b) return fail("Request body must be a JSON object.");
  const extra = onlyKeys(b, ["settlement_rail", "merchant_payout_usd"]);
  if (extra) return fail(extra);
  if (b.settlement_rail === "tron:usdt") return fail("settlement_rail tron:usdt (USDT on TRC20) is no longer offered; use base:usdc.");
  if (!isStablecoinRail(b.settlement_rail)) return fail("settlement_rail must be base:usdc.");
  if (typeof b.merchant_payout_usd !== "string" || b.merchant_payout_usd.length > 16 || !STABLECOIN_USD_RE.test(b.merchant_payout_usd)) {
    return fail("merchant_payout_usd must be a USD decimal string with at most 6 decimals.");
  }
  if (usdToMicros(b.merchant_payout_usd) === 0n) return fail("merchant_payout_usd must be positive.");
  return ok({ settlement_rail: b.settlement_rail, merchant_payout_usd: b.merchant_payout_usd });
}

export function checkSettlementCreate(body: unknown): Check<StablecoinSettlementCreate> {
  const b = asObject(body);
  if (!b) return fail("Request body must be a JSON object.");
  const extra = onlyKeys(b, ["session_id", "settlement_rail", "merchant_payout_address", "buyer_refund_address"]);
  if (extra) return fail(extra);
  if (!isValidSessionId(b.session_id)) return fail("session_id must be a pay_<32 hex> Pay session id.");
  if (b.settlement_rail === "tron:usdt") return fail("settlement_rail tron:usdt (USDT on TRC20) is no longer offered; use base:usdc.");
  if (!isStablecoinRail(b.settlement_rail)) return fail("settlement_rail must be base:usdc.");
  const payout = validatePayoutAddress(b.settlement_rail, b.merchant_payout_address);
  if (!payout.ok) return fail(payout.error);
  const refund = validateBuyerRefundAddress(b.buyer_refund_address);
  if (!refund.ok) return fail(refund.error);
  return ok({ session_id: b.session_id, settlement_rail: b.settlement_rail, merchant_payout_address: payout.value, buyer_refund_address: refund.value });
}

export function checkPaymentSubmit(body: unknown): Check<StablecoinPaymentSubmit> {
  const b = asObject(body);
  if (!b) return fail("Request body must be a JSON object.");
  const extra = onlyKeys(b, ["buyer_kas_txid"]);
  if (extra) return fail(extra);
  if (typeof b.buyer_kas_txid !== "string" || !/^[0-9a-fA-F]{64}$/.test(b.buyer_kas_txid.trim())) return fail("buyer_kas_txid must be 64 hex characters.");
  return ok({ buyer_kas_txid: b.buyer_kas_txid.trim().toLowerCase() });
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export function isValidSettlementId(value: unknown): value is string {
  return typeof value === "string" && UUID_RE.test(value);
}

// Responses --------------------------------------------------------------------------------------------------------

export interface StablecoinConfig {
  enabled: boolean;
  network: string;
  provider_mode: "mock" | "live";
  rails: StablecoinRailName[];
  fee_bearer: "buyer";
  platform_fee_bps: number;
  platform_fee_min_sompi: bigint;
  max_spread_bps: number;
  caps: BetaCaps;
}

const DECIMAL_RE = /^(0|[1-9][0-9]{0,12})(\.[0-9]{1,18})?$/;
function isNonNegInt(v: unknown): v is number {
  return typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
}
function isDecimal(v: unknown): v is string {
  return typeof v === "string" && DECIMAL_RE.test(v);
}
function isIso(v: unknown): v is string {
  return typeof v === "string" && v.length <= 40 && Number.isFinite(Date.parse(v));
}
function isShortString(v: unknown, max = 128): v is string {
  return typeof v === "string" && v.length > 0 && v.length <= max;
}
function optHex(v: unknown, re: RegExp): v is string | null {
  return v === null || v === undefined || (typeof v === "string" && re.test(v));
}

export function parseStablecoinConfig(raw: unknown): StablecoinConfig | null {
  const b = asObject(raw);
  if (!b || typeof b.enabled !== "boolean" || !isShortString(b.network, 40)) return null;
  if (b.provider_mode !== "mock" && b.provider_mode !== "live") return null;
  if (!Array.isArray(b.rails) || !b.rails.every(isStablecoinRail)) return null;
  const minSompi = toSompi(b.platform_fee_min_sompi);
  if (!isNonNegInt(b.platform_fee_bps) || minSompi === null || !isNonNegInt(b.max_spread_bps)) return null;
  if (!isDecimal(b.beta_max_checkout_usd) || !isDecimal(b.beta_daily_merchant_cap_usd) || !isDecimal(b.beta_daily_global_cap_usd)) return null;
  return {
    enabled: b.enabled,
    network: b.network,
    provider_mode: b.provider_mode,
    rails: [...b.rails] as StablecoinRailName[],
    fee_bearer: "buyer",
    platform_fee_bps: b.platform_fee_bps,
    platform_fee_min_sompi: minSompi,
    max_spread_bps: b.max_spread_bps,
    caps: { checkoutUsd: b.beta_max_checkout_usd, merchantDailyUsd: b.beta_daily_merchant_cap_usd, globalDailyUsd: b.beta_daily_global_cap_usd },
  };
}

export interface StablecoinQuote {
  provider: string;
  rail: StablecoinRailName;
  fee_bearer: "buyer";
  merchant_payout_usd: string;
  swap_input_sompi: bigint;
  protocol_fee_sompi: bigint;
  total_buyer_sompi: bigint;
  implied_kas_usd: string;
  oracle_kas_usd: string;
  spread_bps: number;
  treasury_address: string;
  valid_until: string;
}

export function parseStablecoinQuote(raw: unknown): StablecoinQuote | null {
  const b = asObject(raw);
  if (!b || !isShortString(b.provider, 32) || !isStablecoinRail(b.rail) || (b.fee_bearer !== undefined && b.fee_bearer !== "buyer")) return null;
  const x = toSompi(b.swap_input_sompi);
  const f = toSompi(b.protocol_fee_sompi);
  const t = toSompi(b.total_buyer_sompi);
  if (x === null || f === null || t === null || x <= 0n || x + f !== t) return null;
  if (!isDecimal(b.merchant_payout_usd) || !isDecimal(b.implied_kas_usd) || !isDecimal(b.oracle_kas_usd) || !isNonNegInt(b.spread_bps)) return null;
  if (typeof b.treasury_address !== "string" || !isPayKaspaAddress(b.treasury_address.toLowerCase()) || !isIso(b.valid_until)) return null;
  return {
    provider: b.provider, rail: b.rail, fee_bearer: "buyer", merchant_payout_usd: b.merchant_payout_usd, swap_input_sompi: x, protocol_fee_sompi: f,
    total_buyer_sompi: t, implied_kas_usd: b.implied_kas_usd, oracle_kas_usd: b.oracle_kas_usd, spread_bps: b.spread_bps,
    treasury_address: b.treasury_address, valid_until: b.valid_until,
  };
}

export interface StablecoinSettlement {
  id: string;
  session_id: string;
  network: string;
  rail: StablecoinRailName;
  provider: string;
  status: SwapStatus;
  provider_status: string | null;
  fee_bearer: "buyer";
  merchant_payout_usd: string;
  merchant_payout_address: string;
  buyer_refund_address: string;
  swap_deposit_address: string;
  treasury_address: string;
  swap_input_sompi: bigint;
  protocol_fee_sompi: bigint;
  total_buyer_sompi: bigint;
  quote_expires_at: string;
  buyer_kas_txid: string | null;
  swap_order_id: string;
  swap_tx_hash: string | null;
  merchant_stablecoin_tx_hash: string | null;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
  settled_at: string | null;
  /** Swap spread of the locked quote in bps, when the gateway reports it (drives the Swap spread line). */
  spread_bps: number | null;
}

const HEX64 = /^[0-9a-f]{64}$/i;
const PAYOUT_HASH = /^(0x)?[0-9a-f]{64}$/i;

/**
 * Strict StablecoinSettlementOut parser: the two outputs must match swap_deposit / protocol_fee exactly
 * (addresses and amounts) and add up to total_buyer_sompi; the deposit address is never the treasury.
 */
export function parseStablecoinSettlement(raw: unknown): StablecoinSettlement | null {
  const b = asObject(raw);
  if (!b || !isValidSettlementId(b.id) || !isValidSessionId(b.session_id) || !isShortString(b.network, 40) || !isStablecoinRail(b.rail)) return null;
  if (!isShortString(b.provider, 32) || !isSwapStatus(b.status) || !(b.provider_status === null || b.provider_status === undefined || isShortString(b.provider_status, 32))) return null;
  if (b.fee_bearer !== undefined && b.fee_bearer !== "buyer") return null;
  if (!isDecimal(b.merchant_payout_usd) || !isShortString(b.merchant_payout_address) || !isShortString(b.buyer_refund_address)) return null;
  if (typeof b.swap_deposit_address !== "string" || typeof b.treasury_address !== "string") return null;
  const deposit = b.swap_deposit_address;
  const treasury = b.treasury_address;
  if (!isPayKaspaAddress(deposit.toLowerCase()) || !isPayKaspaAddress(treasury.toLowerCase()) || deposit.toLowerCase() === treasury.toLowerCase()) return null;
  const x = toSompi(b.swap_input_sompi);
  const f = toSompi(b.protocol_fee_sompi);
  const t = toSompi(b.total_buyer_sompi);
  if (x === null || f === null || t === null || x <= 0n || x + f !== t) return null;
  if (b.outputs !== undefined) {
    // Two outputs, or a single swap deposit output when the protocol fee is 0 (testnet-10 launch tier).
    if (!Array.isArray(b.outputs) || b.outputs.length !== (f === 0n ? 1 : 2)) return null;
    const [o1, o2] = b.outputs.map(asObject);
    if (!o1 || o1.role !== "swap_deposit" || o1.address !== deposit || toSompi(o1.amount_sompi) !== x) return null;
    if (f > 0n && (!o2 || o2.role !== "protocol_fee" || o2.address !== treasury || toSompi(o2.amount_sompi) !== f)) return null;
  }
  if (!isIso(b.quote_expires_at) || !isIso(b.created_at) || !isIso(b.updated_at) || !(b.settled_at === null || b.settled_at === undefined || isIso(b.settled_at))) return null;
  if (!optHex(b.buyer_kas_txid, HEX64) || !optHex(b.swap_tx_hash, PAYOUT_HASH) || !optHex(b.merchant_stablecoin_tx_hash, PAYOUT_HASH)) return null;
  if (!isShortString(b.swap_order_id)) return null;
  const err = (v: unknown, max: number) => (typeof v === "string" ? v.slice(0, max) : null);
  return {
    id: b.id, session_id: b.session_id, network: b.network, rail: b.rail, provider: b.provider, status: b.status,
    provider_status: typeof b.provider_status === "string" ? b.provider_status : null, fee_bearer: "buyer",
    merchant_payout_usd: b.merchant_payout_usd, merchant_payout_address: b.merchant_payout_address, buyer_refund_address: b.buyer_refund_address,
    swap_deposit_address: deposit, treasury_address: treasury, swap_input_sompi: x, protocol_fee_sompi: f, total_buyer_sompi: t,
    quote_expires_at: b.quote_expires_at, buyer_kas_txid: (b.buyer_kas_txid as string | null | undefined) ?? null, swap_order_id: b.swap_order_id,
    swap_tx_hash: (b.swap_tx_hash as string | null | undefined) ?? null, merchant_stablecoin_tx_hash: (b.merchant_stablecoin_tx_hash as string | null | undefined) ?? null,
    error_code: err(b.error_code, 64), error_message: err(b.error_message, 300), created_at: b.created_at, updated_at: b.updated_at,
    settled_at: (b.settled_at as string | null | undefined) ?? null,
    spread_bps: isNonNegInt(b.spread_bps) && b.spread_bps <= 10_000 ? b.spread_bps : null,
  };
}

// 3-hash settlement view -----------------------------------------------------------------------------------------

export interface SettlementHashRow {
  key: "buyer_kas_txid" | "swap_order_id" | "swap_tx_hash" | "merchant_stablecoin_tx_hash";
  label: string;
  chain: string;
  value: string | null;
  short: string;
}

export function shortenHash(value: string, head = 10, tail = 8): string {
  return value.length <= head + tail + 1 ? value : value.slice(0, head) + "…" + value.slice(-tail);
}

/**
 * The settlement references in display order: the 3 reconciliation hashes (buyer's Kaspa txid, the provider's deposit
 * (payin) tx, the merchant payout) plus the swap provider's order id, which is how the swap is looked up at the provider.
 */
export function settlementHashes(s: Pick<StablecoinSettlement, "rail" | "buyer_kas_txid" | "swap_order_id" | "swap_tx_hash" | "merchant_stablecoin_tx_hash">): SettlementHashRow[] {
  const payoutChain = s.rail === "base:usdc" ? "USDC on Base" : "USDT on TRC20";
  const row = (key: SettlementHashRow["key"], label: string, chain: string, value: string | null): SettlementHashRow => ({
    key, label, chain, value, short: value ? shortenHash(value) : "Pending",
  });
  return [
    row("buyer_kas_txid", "Buyer KAS txid", SC_NET_NAME, s.buyer_kas_txid),
    row("swap_order_id", "Swap provider order ID", "", s.swap_order_id),
    row("swap_tx_hash", "Provider deposit (payin) tx", "Kaspa", s.swap_tx_hash),
    row("merchant_stablecoin_tx_hash", "Merchant payout hash", payoutChain, s.merchant_stablecoin_tx_hash),
  ];
}

/** Human text for the gateway's stable error codes (pay_routes.py + swap/types.py). */
export const STABLECOIN_ERROR_TEXT: Record<string, string> = {
  stablecoin_settlement_disabled: "Stablecoin settlement is not enabled on this gateway.",
  swap_cap_exceeded: "This checkout would exceed a stablecoin limit. Pay with Direct KAS or try a smaller amount.",
  invalid_refund_address: "The refund address was rejected. Use a " + SC_HRP + ": address you own.",
  invalid_payout_address: "The merchant payout address was rejected for this rail.",
  invalid_amount: "The amount was rejected. Enter a positive USD amount such as 49.99.",
  unsupported_rail: "This rail is not supported.",
  swap_error: "The swap provider reported an error. Try again shortly or pay with Direct KAS.",
  swap_quote_failed: "The swap provider could not quote this amount. Try again shortly.",
  swap_spread_exceeded: "The swap provider's rate is too far from the oracle rate right now. Try again shortly.",
  swap_oracle_unavailable: "The KAS/USD oracle is unavailable. Try again shortly.",
  swap_liquidity_bounds: "This amount is outside the swap provider's limits.",
  swap_circuit_open: "Swap providers are temporarily paused. Try again shortly or pay with Direct KAS.",
  swap_provider_unavailable: "No swap provider is available right now. Try again shortly or pay with Direct KAS.",
  order_not_found: "No such KasGate Pay order for this merchant.",
  order_not_pending: "Only a pending, non-sandbox Pay order can settle in stablecoins.",
  settlement_exists: "This Pay order already has a stablecoin settlement.",
  settlement_not_found: "No such stablecoin settlement.",
  settlement_already_paid: "This settlement is already bound to another transaction.",
  settlement_closed: "This settlement is closed.",
  settlement_expired: "This settlement expired.",
  quote_expired: "The fixed-rate quote expired before the payment arrived. Start a new checkout.",
  txid_already_used: "This transaction id was already used for another payment.",
  order_already_settled: "This order was already settled another way.",
  payment_not_found: "That transaction was not found on " + SC_NET_NAME + " yet. Check the txid, wait for it to confirm, and try again.",
  invalid_payment: "That transaction does not pay both outputs exactly as quoted, so it was not accepted.",
  invalid_fee_split: "That transaction does not pay both outputs exactly as quoted, so it was not accepted.",
  invalid_payout: "That transaction does not pay the quoted outputs, so it was not accepted.",
  invalid_payment_header: "That transaction could not be verified.",
  rpc_unavailable: "The Kaspa node is unavailable right now. Try again shortly.",
  service_unavailable: "The payment ledger is unavailable right now. Try again shortly.",
};

const CODE_LIKE = /^[a-z][a-z0-9_]{2,63}$/;

/**
 * Both error shapes: {error: message, code} (KasGate Next.js proxy) and {error: code, message} (raw gateway).
 * Returns the machine code (or "") and the human message (or "").
 */
export function normalizeStablecoinError(data: unknown): { code: string; message: string } {
  if (!data || typeof data !== "object") return { code: "", message: "" };
  const d = data as { error?: unknown; code?: unknown; message?: unknown };
  const err = typeof d.error === "string" ? d.error : "";
  const msg = typeof d.message === "string" ? d.message : "";
  if (typeof d.code === "string" && CODE_LIKE.test(d.code)) return { code: d.code, message: err && !CODE_LIKE.test(err) ? err : msg };
  if (err && CODE_LIKE.test(err)) return { code: err, message: msg };
  return { code: "", message: err || msg };
}

/** Buyer/merchant-facing text for an error body of either shape. A raw machine code is never returned. */
export function stablecoinErrorMessage(data: unknown, status: number): string {
  const { code, message } = normalizeStablecoinError(data);
  const fallback = message && !CODE_LIKE.test(message) ? message.slice(0, 200) : "Request failed (" + status + ").";
  return stablecoinErrorText(code, fallback);
}

/** "0% under 26.67 KAS, 0.75% from 26.67 KAS" rendered from the gateway's /config (platform_fee_bps, platform_fee_min_sompi). */
export function feeRuleText(feeBps: number = DEFAULT_PROTOCOL_FEE_BPS, feeMinSompi: bigint = DEFAULT_PROTOCOL_FEE_MIN_SOMPI): string {
  if (feeBps === 0) return "0% (launch tier, no fee output)";
  if (feeBps > 0) {
    // KasGate Pay: waived below the minimum fee, exact percentage from the threshold where it reaches it.
    const centiKas = (feeMinSompi * 10_000n / BigInt(feeBps) + 500_000n) / 1_000_000n;
    const threshold = (centiKas / 100n).toString() + "." + (centiKas % 100n).toString().padStart(2, "0");
    const w = Math.floor(feeBps / 100);
    const fr = feeBps % 100;
    const rate = w + (fr ? "." + String(fr).padStart(2, "0").replace(/0$/, "") : "") + "%";
    return "0% under " + threshold + " KAS, " + rate + " from " + threshold + " KAS";
  }
  const whole = Math.floor(feeBps / 100);
  const frac = feeBps % 100;
  const pct = whole + (frac ? "." + String(frac).padStart(2, "0").replace(/0$/, "") : "") + "%";
  const kas = formatSompiAsKas(feeMinSompi).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
  return "max(" + pct + ", " + kas + " KAS)";
}

export function stablecoinErrorText(code: unknown, fallback: string): string {
  return typeof code === "string" && Object.prototype.hasOwnProperty.call(STABLECOIN_ERROR_TEXT, code) ? STABLECOIN_ERROR_TEXT[code]! : fallback;
}

/**
 * User-facing label for a settlement's internal swap provider id. Internal ids such as the live
 * partner names are never rendered; only the testnet-10 simulated provider gets its own label.
 */
export function swapProviderLabel(provider: string | null | undefined): string {
  return typeof provider === "string" && provider.trim().toLowerCase() === "mock"
    ? "Simulated swap partner (TN10)"
    : "Swap liquidity partner";
}
