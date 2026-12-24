/**
 * Direct kUSDT (KCC-20) settlement on Kaspa Testnet 10, rail kusdt:kaspa (docs/KUSDT_KCC20_TN10_SPEC.md).
 * Testnet 10 only and experimental. On Mainnet, and on any network that is not exactly Testnet 10, the rail stays
 * disabled ("Coming soon on Mainnet"). Pure helpers shared by the checkout UI, the wallet adapter and the tests.
 */

/** Pinned Testnet 10 kUSDT covenant id. */
export const KUSDT_TN10_COVENANT_ID = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb";
export const KUSDT_DECIMALS = 6;
const KUSDT_UNIT = 1_000_000n;
/** kusdt_send accepts 1 to 10^18 base units. */
const KUSDT_MAX_UNITS = 10n ** 18n;

/**
 * Strict network gate: true only for "kaspa:testnet-10" or "testnet-10" (case and surrounding whitespace ignored).
 * Mainnet, an unset value, and anything unrecognized fail closed.
 */
export function isKusdtTestnetNetwork(network: unknown): boolean {
  if (typeof network !== "string") return false;
  const n = network.trim().toLowerCase();
  return n === "kaspa:testnet-10" || n === "testnet-10";
}

/** The raw build network (NEXT_PUBLIC_KASPA_NETWORK), defaulting to Testnet 10 exactly like lib/config.ts. */
export const KUSDT_BUILD_NETWORK: string = process.env.NEXT_PUBLIC_KASPA_NETWORK ?? "kaspa:testnet-10";
/** True when this build serves Kaspa Testnet 10 and may offer direct kUSDT settlement. */
export const KUSDT_TN10_ENABLED: boolean = isKusdtTestnetNetwork(KUSDT_BUILD_NETWORK);

export const KUSDT_EXPERIMENTAL_STATUS = "Testnet 10 experimental";
export const KUSDT_MAINNET_STATUS = "Coming soon on Mainnet";
export const KUSDT_EXPERIMENTAL_SUB =
  "Direct Kaspa L1 settlement in kUSDT through a KCC-20 covenant, with 6 decimals and no cross chain swap. Experimental on Testnet 10.";
export const KUSDT_MAINNET_SUB =
  "Direct kUSDT settlement on Kaspa L1 is experimental on Testnet 10. Mainnet stays gated until an independent audit and liquidity.";
export const KUSDT_WALLET_NOTE =
  "Paying straight from a browser extension needs kUSDT Wallet on Testnet 10. With any other wallet, send the exact amount below from your wallet, then paste the transaction ID.";

export interface KusdtTile {
  id: "kusdt:kaspa";
  label: string;
  status: string;
  title: string;
  sub: string;
  enabled: boolean;
  disabled: boolean;
}

/** The kUSDT tile for a network: enabled and experimental on Testnet 10, disabled and "Coming soon on Mainnet" elsewhere. */
export function kusdtTileFor(network: unknown): KusdtTile {
  const enabled = isKusdtTestnetNetwork(network);
  const status = enabled ? KUSDT_EXPERIMENTAL_STATUS : KUSDT_MAINNET_STATUS;
  return {
    id: "kusdt:kaspa",
    label: "kUSDT on Kaspa L1",
    status,
    title: "kUSDT on Kaspa L1 \u00b7 " + status,
    sub: enabled ? KUSDT_EXPERIMENTAL_SUB : KUSDT_MAINNET_SUB,
    enabled,
    disabled: !enabled,
  };
}

/** Base units (BigInt) to an exact 6 decimal kUSDT string, e.g. 1999550n -> "1.999550". */
export function kusdtUnitsToDecimal(units: bigint): string {
  if (units < 0n) throw new RangeError("kUSDT units must not be negative");
  const whole = units / KUSDT_UNIT;
  const frac = (units % KUSDT_UNIT).toString().padStart(KUSDT_DECIMALS, "0");
  return whole.toString() + "." + frac;
}

/** Exact decimal kUSDT string (at most 6 decimals) to base units, or null. Never uses floating point. */
export function kusdtDecimalToUnits(amount: unknown): bigint | null {
  if (typeof amount !== "string" || !/^(0|[1-9][0-9]{0,18})(\.[0-9]{1,6})?$/.test(amount)) return null;
  const [whole, frac = ""] = amount.split(".");
  return BigInt(whole!) * KUSDT_UNIT + BigInt(frac.padEnd(KUSDT_DECIMALS, "0"));
}

/** Base units as kusdt_send expects them: decimal string, 1 to 10^18, no leading zero. */
export function kusdtSendAmount(units: bigint): string | null {
  if (units < 1n || units > KUSDT_MAX_UNITS) return null;
  return units.toString();
}

/** A USD order amount ("29.00") as the 1:1 kUSDT amount with 6 decimals ("29.000000"). */
export function usdToKusdtDecimal(amountUsd: unknown): string | null {
  const text = typeof amountUsd === "number" && Number.isFinite(amountUsd) ? amountUsd.toFixed(2) : amountUsd;
  if (typeof text !== "string" || !/^(0|[1-9][0-9]{0,12})(\.[0-9]{1,2})?$/.test(text.trim())) return null;
  const units = kusdtDecimalToUnits(text.trim());
  return units === null ? null : kusdtUnitsToDecimal(units);
}

const KUSDT_IDS = new Set(["kusdt:kaspa", "kaspa:kusdt", "kusdt"]);
function namesKusdt(v: unknown): boolean {
  return typeof v === "string" && KUSDT_IDS.has(v.trim().toLowerCase());
}

/** True when a session, payment link or settlement block names the kusdt:kaspa rail. */
export function isKusdtCheckout(source: unknown): boolean {
  if (!source || typeof source !== "object") return false;
  const s = source as Record<string, unknown>;
  if (namesKusdt(s.rail) || namesKusdt(s.settlement_rail) || namesKusdt(s.settlement_asset) || namesKusdt(s.settlement)) return true;
  if (typeof s.settlement_asset === "string" && typeof s.settlement_chain === "string") {
    const pair = s.settlement_asset.trim().toLowerCase() + ":" + s.settlement_chain.trim().toLowerCase();
    if (pair === "kusdt:kaspa" || pair === "kaspa:kusdt") return true;
  }
  if (s.kusdt_settlement && typeof s.kusdt_settlement === "object") return true;
  const block = s.stablecoin_settlement;
  if (block && typeof block === "object" && namesKusdt((block as Record<string, unknown>).rail)) return true;
  return false;
}

export interface KusdtPaymentDetails {
  address: string;
  amount: string;
  units: bigint;
  covenantId: string;
}

const TN10_ADDRESS_RE = /^kaspatest:[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$/;

function unitsFrom(v: unknown): bigint | null {
  if (typeof v === "number" && Number.isSafeInteger(v) && v > 0) return BigInt(v);
  if (typeof v === "string" && /^[1-9][0-9]{0,18}$/.test(v)) return BigInt(v);
  return null;
}

/**
 * Payment details for a kUSDT checkout: the merchant kaspatest: address, the exact 6 decimal amount and the covenant id.
 * Returns null (fail closed, nothing payable shown) unless the address is a Testnet 10 address and an amount is known.
 */
export function kusdtPaymentDetails(session: unknown, link?: unknown): KusdtPaymentDetails | null {
  const s = session && typeof session === "object" ? (session as Record<string, unknown>) : {};
  const l = link && typeof link === "object" ? (link as Record<string, unknown>) : {};
  const block = s.kusdt_settlement && typeof s.kusdt_settlement === "object" ? (s.kusdt_settlement as Record<string, unknown>) : {};
  const address = [block.merchant_address, block.address, s.settlement_address, s.merchant_address, s.deposit_address, l.settlement_address].find(
    (v) => typeof v === "string" && TN10_ADDRESS_RE.test(v.trim()),
  );
  if (typeof address !== "string") return null;
  // kUSDT always has 6 decimals; a declared decimals value other than 6 fails closed.
  for (const decimals of [block.token_decimals, s.token_decimals, block.decimals]) {
    if (decimals !== undefined && decimals !== null && decimals !== 6) return null;
  }
  // An explicit integer units field that is present but invalid fails closed; it never falls back to amount_usd.
  for (const explicit of [block.amount_units, s.amount_token_units, s.kusdt_amount_units, s.amount_units]) {
    if (explicit !== undefined && explicit !== null && unitsFrom(explicit) === null) return null;
  }
  let units =
    unitsFrom(block.amount_units) ??
    unitsFrom(s.amount_token_units) ??
    unitsFrom(s.kusdt_amount_units) ??
    unitsFrom(s.amount_units);
  if (units === null) {
    for (const v of [block.amount, s.kusdt_amount, s.amount_kusdt]) {
      const u = kusdtDecimalToUnits(v);
      if (u !== null && u > 0n) {
        units = u;
        break;
      }
    }
  }
  if (units === null) {
    const dec = usdToKusdtDecimal(s.amount_usd ?? l.fiat_amount);
    units = dec === null ? null : kusdtDecimalToUnits(dec);
  }
  if (units === null || units < 1n || units > KUSDT_MAX_UNITS) return null;
  // A covenant id from the receipt block or the top level must be exactly the pinned Testnet 10 one.
  // Anything present but malformed (wrong type, empty, bad hex, another id) fails closed; only an absent id uses the pinned one.
  // Every covenant id that is present (receipt block and top level) must be the pinned Testnet 10 one, so a conflict fails closed.
  for (const rawCov of [block.covenant_id, s.covenant_id]) {
    if (rawCov !== undefined && rawCov !== null) {
      if (typeof rawCov !== "string" || rawCov.trim().toLowerCase() !== KUSDT_TN10_COVENANT_ID) return null;
    }
  }
  const covenant = KUSDT_TN10_COVENANT_ID;
  return { address: address.trim(), amount: kusdtUnitsToDecimal(units), units, covenantId: covenant };
}

/** 64 character transaction id; accepts upper case input and normalizes to lower case. Null when invalid. */
export function normalizeKusdtTxid(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const v = value.trim().toLowerCase();
  return /^[0-9a-f]{64}$/.test(v) ? v : null;
}

/** Body of the Pay order confirmation (POST /v1/pay/sessions/{session_id}/confirm via the same origin proxy). */
export function kusdtConfirmBody(txid: unknown): { txid: string } | null {
  const v = normalizeKusdtTxid(txid);
  return v === null ? null : { txid: v };
}

/** Same origin proxy path for confirming a Pay order. */
export function kusdtConfirmPath(sessionId: string): string {
  return "/api/pay/sessions/" + encodeURIComponent(sessionId) + "/confirm";
}

/** Plain English message for a failed confirmation, never a raw internal code. */
export function kusdtConfirmErrorMessage(data: unknown, status: number): string {
  if (data && typeof data === "object") {
    const d = data as Record<string, unknown>;
    const codeLike = /^[a-z][a-z0-9_]{2,63}$/;
    for (const key of ["message", "error", "detail"]) {
      const v = d[key];
      if (typeof v === "string" && v.trim() && !codeLike.test(v.trim()) && v.length <= 300) return v.trim();
    }
  }
  if (status === 404) return "That transaction was not found on Kaspa Testnet 10 yet. Check the transaction ID, wait a moment, and try again.";
  if (status === 409) return "This order already has a confirmation in progress, or that transaction was already used.";
  if (status === 410) return "This checkout has expired. Ask the merchant for a new payment link.";
  return "Could not verify that transaction yet. Wait a moment and try again.";
}

export const KASGATE_RECEIPT_SCHEME_V2 = "kasgate-receipt-v2" as const;

/**
 * Well formed kasgate-receipt-v2 shape check for the sandbox viewer (the signature itself is verified server side).
 * A v2 receipt carries the signed network and, for a Testnet 10 kUSDT settlement, an optional kusdt_settlement block
 * whose covenant id must be the pinned Testnet 10 one and whose decimals must be 6.
 */
export function isKasgateReceiptV2(value: unknown): boolean {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const r = value as Record<string, unknown>;
  const hex64 = (v: unknown) => typeof v === "string" && /^[0-9a-f]{64}$/.test(v);
  if (r.scheme !== KASGATE_RECEIPT_SCHEME_V2) return false;
  if (typeof r.endpoint_slug !== "string" || !/^pay(-sandbox)?\//.test(r.endpoint_slug)) return false;
  if (!hex64(r.key_id) || !hex64(r.request_sha256) || !hex64(r.response_sha256)) return false;
  if (typeof r.response_status !== "number" || typeof r.settled_at !== "string" || !hex64(r.txid)) return false;
  if (typeof r.gateway_signature !== "string" || !/^[0-9a-f]{128}$/.test(r.gateway_signature)) return false;
  if (r.network !== "kaspa:testnet-10" && r.network !== "kaspa:mainnet") return false;
  if (r.kusdt_settlement !== undefined && r.kusdt_settlement !== null) {
    if (typeof r.kusdt_settlement !== "object" || Array.isArray(r.kusdt_settlement)) return false;
    const k = r.kusdt_settlement as Record<string, unknown>;
    if (r.network !== "kaspa:testnet-10") return false;
    if (typeof k.covenant_id !== "string" || k.covenant_id.toLowerCase() !== KUSDT_TN10_COVENANT_ID) return false;
    if (k.decimals !== 6) return false;
    if (!(typeof k.amount_units === "number" && Number.isSafeInteger(k.amount_units) && k.amount_units > 0)) return false;
    if (!hex64(k.txid) || k.txid !== r.txid) return false;
    if (k.network !== "kaspa:testnet-10") return false;
    if (!(typeof k.output_index === "number" && Number.isSafeInteger(k.output_index) && k.output_index >= 0)) return false;
  }
  return true;
}
