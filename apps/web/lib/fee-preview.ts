/**
 * Unified 4-line pre-sign fee preview (KasGate Pay checkout, stablecoin checkout and HTTP 402 / GateKeeper calls).
 * Pure integer maths in sompi; every line is shown before the buyer signs anything.
 *
 *   1. Call / Order      merchant amount (USD and KAS)
 *   2. KasGate Fee       Pay: 0% under 26.67 KAS, 0.75% from 26.67 KAS; 402 / GateKeeper: 1.0%
 *   3. L1 Network Fee    estimated, paid at cost to Kaspa miners (KasGate keeps none of it)
 *   4. Swap spread       stablecoin swaps only (swap liquidity partner), included in the locked fixed-rate quote
 */
import { platformFeeSompi, sompiToKas } from "./kasgate-pay";
import { computeFeeSplit, parseKasToSompi, sompiToKasPlain } from "./sompi";

export const PAY_FEE_RULE_TEXT = "0% under 26.67 KAS, 0.75% from 26.67 KAS";
export const GATEKEEPER_FEE_RULE_TEXT = "1.0%";
export const SWAP_SPREAD_LABEL = "Swap spread";
export const SWAP_PARTNER_FEE_BPS = 40;
/** The Pay fee waiver cut-off as written in public copy (26.67 KAS = 0.2 KAS minimum / 0.75%). */
export const PAY_WAIVER_CUTOFF_KAS = "26.67";
/**
 * Typical Kaspa L1 network fee for a one- or two-output payment, in sompi (0.0001 KAS). It is an estimate only: the
 * buyer's wallet sets the real fee from the transaction mass and pays it to miners at cost.
 */
export const L1_NETWORK_FEE_ESTIMATE_SOMPI = 10_000n;

export type FeePreviewKey = "order" | "kasgate_fee" | "network_fee" | "swap_spread";

export interface FeePreviewLine {
  key: FeePreviewKey;
  label: string;
  /** Main value, e.g. "$4.99" or "0.2 KAS". */
  value: string;
  /** Secondary value, e.g. the KAS equivalent of a USD amount. */
  detail: string | null;
  /** One short plain-language note. */
  note: string;
}

function kas(sompi: bigint): string {
  return sompiToKas(sompi) + " KAS";
}

function bpsText(bps: number): string {
  const whole = Math.floor(bps / 100);
  const frac = String(bps % 100).padStart(2, "0").replace(/0+$/, "");
  return whole + (frac ? "." + frac : bps % 100 === 0 && bps === 100 ? ".0" : "") + "%";
}

export interface PayFeePreviewInput {
  /** Order amount in USD as a decimal string ("4.99"). */
  amountUsd: string;
  /** KAS the order is worth at the locked rate (gross, sompi); null while the quote loads. */
  orderSompi: bigint | null;
  /** Platform fee in bps from the gateway config (75 by default; 0 on the testnet-10 launch tier). */
  feeBps?: number;
  /** Stablecoin swap only: the quote's swap spread in bps (inside the swap deposit). */
  swapSpreadBps?: number | null;
}

/** KasGate Pay fee in sompi for a gross order amount (0% under 26.67 KAS, ceil(0.75%) from 26.67 KAS). */
export function payFeeSompi(orderSompi: bigint, feeBps = 75): bigint {
  if (!Number.isInteger(feeBps) || feeBps <= 0) return 0n;
  return platformFeeSompi(orderSompi, BigInt(feeBps));
}

/** 4-line preview for a KasGate Pay checkout (Direct KAS or a stablecoin rail). */
export function buildPayFeePreview(input: PayFeePreviewInput): FeePreviewLine[] {
  const feeBps = input.feeBps ?? 75;
  const order = input.orderSompi;
  const fee = order === null ? null : payFeeSompi(order, feeBps);
  const lines: FeePreviewLine[] = [
    {
      key: "order",
      label: "Call / Order",
      value: "$" + input.amountUsd,
      detail: order === null ? "KAS amount at the locked rate" : "\u2248 " + kas(order),
      note: "What the merchant charges.",
    },
    {
      key: "kasgate_fee",
      label: "KasGate Fee",
      value: fee === null ? (feeBps === 0 ? "0%" : PAY_FEE_RULE_TEXT) : fee === 0n ? "0 KAS" : kas(fee),
      detail: feeBps === 0 ? "0% (testnet-10 launch tier)" : fee === null ? null : fee === 0n ? "0% under 26.67 KAS" : bpsText(feeBps) + " from 26.67 KAS",
      note: feeBps === 0 ? "No KasGate fee during the testnet-10 launch." : PAY_FEE_RULE_TEXT + ". No other KasGate fees.",
    },
    {
      key: "network_fee",
      label: "L1 Network Fee",
      value: "\u2248 " + kas(L1_NETWORK_FEE_ESTIMATE_SOMPI),
      detail: "estimated",
      note: "Paid at cost to Kaspa miners and set by your wallet. KasGate keeps none of it.",
    },
  ];
  if (input.swapSpreadBps !== undefined) {
    const spread = input.swapSpreadBps;
    lines.push({
      key: "swap_spread",
      label: SWAP_SPREAD_LABEL,
      value: spread === null || !Number.isInteger(spread) || spread < 0 ? "Shown with the quote" : bpsText(spread),
      detail: order !== null && spread !== null && Number.isInteger(spread) && spread >= 0 ? "\u2248 " + kas((order * BigInt(spread)) / 10_000n) : null,
      note: "The locked fixed-rate quote includes conversion, network and swap liquidity partner costs. The exact KAS sent and the exact stablecoin received are shown before you confirm.",
    });
  }
  return lines;
}

export interface CallFeePreviewInput {
  /** Price of one call in sompi. */
  priceSompi: bigint;
  /** On-chain output floor F (flat fee floor) from the gateway directory. */
  minOutputSompi: bigint;
  /** Optional USD value of the price for the first line. */
  priceUsd?: string | null;
}

/** 4-line preview for an HTTP 402 / GateKeeper call (1.0%, never below the on-chain output floor). No swap line. */
export function buildCallFeePreview(input: CallFeePreviewInput): FeePreviewLine[] {
  const split = computeFeeSplit(input.priceSompi, input.minOutputSompi);
  return [
    {
      key: "order",
      label: "Call / Order",
      value: input.priceUsd ? "$" + input.priceUsd : kas(split.total),
      detail: input.priceUsd ? "\u2248 " + kas(split.total) : null,
      note: "What the buyer pays for one call.",
    },
    {
      key: "kasgate_fee",
      label: "KasGate Fee",
      value: kas(split.fee),
      detail: GATEKEEPER_FEE_RULE_TEXT,
      note: "1.0% of the price, rounded up, never below the on-chain output floor. Taken from the price; the buyer pays nothing extra.",
    },
    {
      key: "network_fee",
      label: "L1 Network Fee",
      value: "\u2248 " + kas(L1_NETWORK_FEE_ESTIMATE_SOMPI),
      detail: "estimated",
      note: "Paid at cost to Kaspa miners by the buyer's wallet. KasGate keeps none of it.",
    },
  ];
}


export const SELLER_PREPAID_NOTE = "Buyers who pay from prepaid credit pay 1% on deposits of 20 KAS or more, and you keep the full listed price on every call. Deposits below 20 KAS carry a 0.2 KAS fee on standard endpoints. Kaspa node endpoints are charged 1.5% on prepaid deposits, with a minimum fee of 0.2 KAS.";

/** Published minimum fee for a direct call, used only until the gateway pricing parameters are available. */
const DEFAULT_DIRECT_FEE_FLOOR_SOMPI = 20_000_000n;

/** Gateway offers the exact scheme only from this merchant amount (0.2 KAS). */
const EXACT_MIN_MERCHANT_SOMPI = 20_000_000n;

export function sellerProceedsPreview(
  price: string,
  minOutputSompi: bigint = DEFAULT_DIRECT_FEE_FLOOR_SOMPI,
  scheme?: "exact",
): { kept: string; fee: string } | null {
  const priceSompi = parseKasToSompi(price);
  if (priceSompi === null) return null;
  if (scheme === "exact") {
    return priceSompi < EXACT_MIN_MERCHANT_SOMPI ? null : { kept: sompiToKasPlain(priceSompi), fee: "0" };
  }
  const split = computeFeeSplit(priceSompi, minOutputSompi);
  if (split.merchant < 0n) return null;
  return { kept: sompiToKasPlain(split.merchant), fee: sompiToKasPlain(split.fee) };
}
