import { isKaspaPayAddress, isValidSessionId, type Check } from "./kasgate-pay";
import {
  isPaymentLinkAsset,
  PAYMENT_LINK_ASSETS,
  type PaymentLinkSettlementAsset,
} from "./pay-links";
import { siteUrl } from "./seo";

/**
 * Shared types, strict validators, and countertop keypad helpers for
 * KasGate Pay v2 Phase B (/pos Counter Mode + Read-Only Staff PINs).
 */

export const POS_PRESET_AMOUNTS = ["5.00", "10.00", "25.00", "50.00"] as const;
export const POS_MAX_FIAT_AMOUNT = 1_000_000;
export const POS_SUPPORTED_ASSETS = PAYMENT_LINK_ASSETS;

export interface PosPinRecord {
  id: string;
  label: string;
  is_active: boolean;
  last_used_at: string | null;
  created_at: string;
}

export interface PosUnlockSession {
  expires_at: string;
  merchant_id: string;
  merchant_name: string;
  pin_label: string;
  default_settlement_asset: PaymentLinkSettlementAsset;
  supported_assets: PaymentLinkSettlementAsset[];
}

export interface PosReceipt {
  session_id: string;
  order_id: string | null;
  created_at: string;
  confirmed_at: string | null;
  amount_usd: string | number;
  fiat_currency: string;
  settlement_asset: string;
  settled_amount: string | number | null;
  display_state: string;
  item_label: string | null;
  kaspa_tx_hash: string | null;
}

export interface CreatePosPinInput {
  label: string;
  pin: string;
}

export interface PosUnlockInput {
  merchant_id: string;
  pin: string;
}

export interface CreatePosChargeInput {
  fiat_amount: string;
  fiat_currency?: "USD";
  settlement_asset?: PaymentLinkSettlementAsset;
  item_label?: string;
  buyer_refund_address?: string;
}

const POS_PIN_RE = /^[0-9]{4,8}$/;
const POS_PIN_ID_RE = /^[A-Za-z0-9_-]{3,64}$/;
const POS_MERCHANT_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;
const POS_FIAT_DECIMAL_RE = /^(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,2})?$/;

function ok<T>(value: T): Check<T> {
  return { ok: true, value };
}

function fail<T>(error: string): Check<T> {
  return { ok: false, error };
}

export function isValidPosPin(value: unknown): value is string {
  return typeof value === "string" && POS_PIN_RE.test(value);
}

export function isValidPosPinId(value: unknown): value is string {
  return typeof value === "string" && POS_PIN_ID_RE.test(value);
}

export function isValidPosMerchantId(value: unknown): value is string {
  return typeof value === "string" && POS_MERCHANT_ID_RE.test(value.trim());
}

export function isValidPosSessionId(value: unknown): value is string {
  return isValidSessionId(value);
}

function parsePositivePosFiat(raw: unknown): string | null {
  if (typeof raw !== "string" && typeof raw !== "number") return null;
  const s = String(raw).trim();
  if (!POS_FIAT_DECIMAL_RE.test(s)) return null;
  const n = Number(s);
  if (!Number.isFinite(n) || n <= 0 || n > POS_MAX_FIAT_AMOUNT) return null;
  return s;
}

const CREATE_PIN_KEYS = new Set(["label", "pin"]);

export function checkCreatePosPinBody(body: unknown): Check<CreatePosPinInput> {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return fail("Request body must be a JSON object.");
  }
  const b = body as Record<string, unknown>;
  const extra = Object.keys(b).filter((k) => !CREATE_PIN_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");

  if (typeof b.label !== "string") return fail("label: required string (1-64 characters).");
  const label = b.label.trim();
  if (label.length < 1 || label.length > 64) {
    return fail("label: must be 1-64 characters.");
  }

  if (typeof b.pin !== "string" || !POS_PIN_RE.test(b.pin)) {
    return fail("pin: must be 4 to 8 digits.");
  }

  return ok({ label, pin: b.pin });
}

const UNLOCK_KEYS = new Set(["merchant_id", "pin"]);

export function checkPosUnlockBody(body: unknown): Check<PosUnlockInput> {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return fail("Request body must be a JSON object.");
  }
  const b = body as Record<string, unknown>;
  const extra = Object.keys(b).filter((k) => !UNLOCK_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");

  if (typeof b.merchant_id !== "string") return fail("merchant_id: required.");
  const merchantId = b.merchant_id.trim();
  if (!POS_MERCHANT_ID_RE.test(merchantId)) {
    return fail("merchant_id: invalid merchant identifier.");
  }

  if (typeof b.pin !== "string" || !POS_PIN_RE.test(b.pin)) {
    return fail("pin: must be 4 to 8 digits.");
  }

  return ok({ merchant_id: merchantId, pin: b.pin });
}

const CREATE_CHARGE_KEYS = new Set([
  "fiat_amount",
  "fiat_currency",
  "settlement_asset",
  "item_label",
  "buyer_refund_address",
]);

export function checkCreatePosChargeBody(body: unknown): Check<CreatePosChargeInput> {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return fail("Request body must be a JSON object.");
  }
  const b = body as Record<string, unknown>;
  const extra = Object.keys(b).filter((k) => !CREATE_CHARGE_KEYS.has(k));
  if (extra.length > 0) return fail("Unknown field: " + extra[0]!.slice(0, 32) + ".");

  const fiatAmount = parsePositivePosFiat(b.fiat_amount);
  if (!fiatAmount) {
    return fail("fiat_amount: positive amount up to 1,000,000 with up to 2 decimal places.");
  }

  const out: CreatePosChargeInput = { fiat_amount: fiatAmount };

  if (b.fiat_currency !== undefined && b.fiat_currency !== null && b.fiat_currency !== "") {
    if (typeof b.fiat_currency !== "string" || b.fiat_currency.trim().toUpperCase() !== "USD") {
      return fail("fiat_currency: must be USD.");
    }
    out.fiat_currency = "USD";
  }

  if (b.settlement_asset !== undefined && b.settlement_asset !== null && b.settlement_asset !== "") {
    if (!isPaymentLinkAsset(b.settlement_asset)) {
      return fail("settlement_asset: must be KAS, USDC, or USDT.");
    }
    out.settlement_asset = b.settlement_asset;
  }

  if (b.item_label !== undefined && b.item_label !== null && b.item_label !== "") {
    if (typeof b.item_label !== "string") return fail("item_label: must be a string.");
    const trimmed = b.item_label.trim();
    if (trimmed.length > 120) return fail("item_label: maximum 120 characters.");
    if (trimmed.length > 0) out.item_label = trimmed;
  }

  const needsRefund = out.settlement_asset === "USDC" || out.settlement_asset === "USDT";
  if (b.buyer_refund_address !== undefined && b.buyer_refund_address !== null && b.buyer_refund_address !== "") {
    if (typeof b.buyer_refund_address !== "string") {
      return fail("buyer_refund_address: must be a valid Kaspa address.");
    }
    const trimmed = b.buyer_refund_address.trim();
    if (!isKaspaPayAddress(trimmed)) {
      return fail("buyer_refund_address: must be a valid Kaspa address.");
    }
    out.buyer_refund_address = trimmed;
  } else if (needsRefund) {
    return fail("buyer_refund_address: required for USDC and USDT charges.");
  }

  return ok(out);
}

/**
 * Strips `pos_token` from the gateway unlock payload and validates the safe
 * metadata fields returned to the browser. Never forwards `pos_token`.
 */
export function stripPosToken(payload: unknown): PosUnlockSession | null {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return null;
  const p = payload as Record<string, unknown>;
  if (
    typeof p.expires_at !== "string" ||
    typeof p.merchant_id !== "string" ||
    typeof p.merchant_name !== "string" ||
    typeof p.pin_label !== "string"
  ) {
    return null;
  }
  const defaultAsset: PaymentLinkSettlementAsset = isPaymentLinkAsset(p.default_settlement_asset)
    ? p.default_settlement_asset
    : "KAS";
  const rawSupported = Array.isArray(p.supported_assets)
    ? p.supported_assets.filter((item): item is PaymentLinkSettlementAsset => isPaymentLinkAsset(item))
    : [];
  const supported = rawSupported.length > 0 ? Array.from(new Set(rawSupported)) : [defaultAsset];
  return {
    expires_at: p.expires_at,
    merchant_id: p.merchant_id,
    merchant_name: p.merchant_name,
    pin_label: p.pin_label,
    default_settlement_asset: defaultAsset,
    supported_assets: supported,
  };
}

/** Countertop fiat keypad state transition for digits 0-9, ".", "backspace", and "clear". */
export function applyKeypadKey(current: string, key: string): string {
  if (key === "clear") return "";
  if (key === "backspace") return current.length > 0 ? current.slice(0, -1) : "";
  if (key === ".") {
    if (current.includes(".")) return current;
    return current === "" ? "0." : current + ".";
  }
  if (!/^[0-9]$/.test(key)) return current;

  if (current === "0") {
    return key === "0" ? "0" : key;
  }

  const dotIdx = current.indexOf(".");
  if (dotIdx !== -1 && current.length - dotIdx - 1 >= 2) {
    return current;
  }

  const candidate = current + key;
  const num = Number(candidate);
  if (!Number.isFinite(num) || num > POS_MAX_FIAT_AMOUNT) {
    return current;
  }
  return candidate;
}

/** Normalizes a quick-tap preset amount (e.g. "25" or "25.00") for the keypad state. */
export function applyKeypadPreset(preset: string): string {
  const parsed = parsePositivePosFiat(preset);
  if (!parsed) return "";
  return Number(parsed).toFixed(2);
}

/** Converts keypad text to a valid charge string (2 decimal places), or null when zero/empty/invalid. */
export function keypadToChargeAmount(raw: string): string | null {
  const trimmed = raw.trim().replace(/\.$/, "");
  if (!trimmed) return null;
  const parsed = parsePositivePosFiat(trimmed);
  if (!parsed) return null;
  return Number(parsed).toFixed(2);
}

/** Formats raw keypad text for the large countertop display (e.g. "$0.00", "$12.", "$1,250.5"). */
export function formatKeypadDisplay(raw: string): string {
  if (!raw) return "$0.00";
  const parts = raw.split(".");
  const intRaw = parts[0] || "0";
  const intNum = Number(intRaw);
  const intFormatted = Number.isFinite(intNum) ? intNum.toLocaleString("en-US") : intRaw;
  if (parts.length === 1) return "$" + intFormatted;
  return "$" + intFormatted + "." + (parts[1] ?? "");
}

/** Builds the shareable countertop register URL for a merchant. */
export function posRegisterUrl(merchantId: string, baseUrl: string = siteUrl()): string {
  return baseUrl.replace(/\/+$/, "") + "/pos?merchant=" + encodeURIComponent(merchantId.trim());
}

/** Shortens a Kaspa transaction hash for receipt lists. */
export function shortTxHash(hash: string | null | undefined): string {
  if (!hash) return "—";
  const s = hash.trim();
  if (s.length <= 16) return s;
  return s.slice(0, 8) + "…" + s.slice(-6);
}
