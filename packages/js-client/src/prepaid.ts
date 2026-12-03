/** CONTRACT v2.11 prepaid signed reads and shared message builders. */

import { createHash } from "node:crypto";
import {
  BALANCE_STR_RE,
  PREPAID_BALANCE_READ_PURPOSE,
  PREPAID_EMPTY_BODY_HASH,
  PREPAID_REFUND_PURPOSE,
  NONCE_RE,
  PREPAID_REFUNDS_READ_PURPOSE,
  PROXY_PATH_RE,
  SLUG_RE,
  UUID_RE,
} from "./constants.js";
import { InvalidChallengeError } from "./errors.js";
import { decodeHeaderJson, isRecord } from "./protocol.js";

export type BuyerReadPurpose =
  | typeof PREPAID_BALANCE_READ_PURPOSE
  | typeof PREPAID_REFUNDS_READ_PURPOSE;

export interface PrepaidBalance {
  merchant_id: string | null;
  payer_address: string | null;
  balance_sompi: string | null;
  deposited_sompi: string | null;
  debited_sompi: string | null;
  updated_at: string | null;
  refunded_sompi: string | null;
  expired_sompi: string | null;
  refund_hold_sompi: string | null;
  spendable_sompi: string | null;
  expires_at: string | null;
  credited_sompi: string | null;
}

export interface PrepaidRefund {
  refund_id: string;
  slug: string;
  merchant_id: string;
  payer_address: string;
  amount_sompi: string;
  status: string;
  created_at: string;
  reason?: string | null;
  payout_tx_id?: string | null;
  error?: string | null;
}

function optionalSompi(value: unknown, label: string): string | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "string" || !BALANCE_STR_RE.test(value)) {
    throw new Error(`${label} is not a sompi string`);
  }
  return value;
}

function optionalString(value: unknown): string | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") throw new Error("expected a string or null");
  return value;
}

export function parsePrepaidBalance(value: unknown): PrepaidBalance {
  if (!isRecord(value)) throw new Error("prepaid balance is not an object");
  const merchant = optionalString(value.merchant_id);
  if (merchant !== null && !UUID_RE.test(merchant)) throw new Error("merchant_id is not a UUID");
  return {
    merchant_id: merchant,
    payer_address: optionalString(value.payer_address),
    balance_sompi: optionalSompi(value.balance_sompi, "balance_sompi"),
    deposited_sompi: optionalSompi(value.deposited_sompi, "deposited_sompi"),
    debited_sompi: optionalSompi(value.debited_sompi, "debited_sompi"),
    updated_at: optionalString(value.updated_at),
    refunded_sompi: optionalSompi(value.refunded_sompi, "refunded_sompi"),
    expired_sompi: optionalSompi(value.expired_sompi, "expired_sompi"),
    refund_hold_sompi: optionalSompi(value.refund_hold_sompi, "refund_hold_sompi"),
    spendable_sompi: optionalSompi(value.spendable_sompi, "spendable_sompi"),
    expires_at: optionalString(value.expires_at),
    credited_sompi: optionalSompi(value.credited_sompi, "credited_sompi"),
  };
}

export function parsePrepaidRefund(value: unknown): PrepaidRefund {
  if (!isRecord(value)) throw new Error("refund is not an object");
  if (typeof value.refund_id !== "string" || !UUID_RE.test(value.refund_id)) {
    throw new Error("refund_id is not a UUID");
  }
  if (typeof value.slug !== "string" || !SLUG_RE.test(value.slug)) throw new Error("slug is invalid");
  if (typeof value.merchant_id !== "string" || !UUID_RE.test(value.merchant_id)) {
    throw new Error("merchant_id is not a UUID");
  }
  if (typeof value.payer_address !== "string") throw new Error("payer_address is missing");
  if (typeof value.amount_sompi !== "string" || !BALANCE_STR_RE.test(value.amount_sompi)) {
    throw new Error("amount_sompi is invalid");
  }
  if (typeof value.status !== "string" || typeof value.created_at !== "string") {
    throw new Error("refund is missing status or created_at");
  }
  return {
    refund_id: value.refund_id,
    slug: value.slug,
    merchant_id: value.merchant_id,
    payer_address: value.payer_address,
    amount_sompi: value.amount_sompi,
    status: value.status,
    created_at: value.created_at,
    reason: optionalString(value.reason),
    payout_tx_id: optionalString(value.payout_tx_id),
    error: optionalString(value.error),
  };
}

export function buildPrepaidSignedReadMessage(input: {
  domain: string;
  address: string;
  slug: string;
  timestamp: number;
  purpose: string;
}): string {
  return [
    "KasGate",
    `Domain: ${input.domain}`,
    `Purpose: ${input.purpose}`,
    `Address: ${input.address}`,
    `Slug: ${input.slug}`,
    `Timestamp: ${input.timestamp}`,
  ].join("\n");
}

export function buildPrepaidBalanceReadMessage(input: {
  domain: string;
  address: string;
  slug: string;
  timestamp: number;
}): string {
  return buildPrepaidSignedReadMessage({ ...input, purpose: PREPAID_BALANCE_READ_PURPOSE });
}

export function buildPrepaidRefundsReadMessage(input: {
  domain: string;
  address: string;
  slug: string;
  timestamp: number;
}): string {
  return buildPrepaidSignedReadMessage({ ...input, purpose: PREPAID_REFUNDS_READ_PURPOSE });
}

export function prepaidBodyHash(body: Uint8Array | string | undefined | null): string {
  if (body === undefined || body === null || (typeof body === "string" ? body.length === 0 : body.length === 0)) {
    return PREPAID_EMPTY_BODY_HASH;
  }
  const bytes = typeof body === "string" ? Buffer.from(body, "utf8") : Buffer.from(body);
  return createHash("sha256").update(bytes).digest("hex");
}

export function buildPrepaidRefundMessage(input: {
  domain: string;
  action: string;
  address: string;
  merchantId: string;
  amountSompi: bigint;
  refundId: string | null;
  nonce: string;
  expiresAt: string;
}): string {
  return [
    "KasGate",
    `Domain: ${input.domain}`,
    `Purpose: ${PREPAID_REFUND_PURPOSE}`,
    `Action: ${input.action}`,
    `Address: ${input.address}`,
    `Merchant: ${input.merchantId}`,
    `Amount: ${input.amountSompi}`,
    `Refund: ${input.refundId ?? "-"}`,
    `Nonce: ${input.nonce}`,
    `Expires: ${input.expiresAt.replace(/Z$/, "+00:00")}`,
  ].join("\n");
}

export function slugOf(path: string): string {
  const match = PROXY_PATH_RE.exec(path);
  if (match === null || match[1] === undefined) {
    throw new InvalidChallengeError(`${JSON.stringify(path)} is not a KasGate proxy path (/p/<slug>...)`);
  }
  return match[1];
}


/** Positive sompi string, matching Python `PositiveSompiStr` / gateway `SompiStr`: `^[1-9][0-9]{0,17}$`. */
const POSITIVE_SOMPI_RE = /^[1-9][0-9]{0,17}$/;

export interface PrepaidReceipt {
  debitId: string;
  nonce: string;
  amountSompi: string;
  balanceSompi: string;
  status: "debited" | "refunded";
  /** Metered endpoints only: `amountSompi` is the reserved maximum; this is what the call cost. */
  chargedSompi: string | null;
  units: number | null;
  unit: string | null;
  receipt: unknown | null;
}

function optionalChargedSompi(value: unknown): string | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "string" || !POSITIVE_SOMPI_RE.test(value)) {
    throw new Error("chargedSompi is not a positive sompi string");
  }
  return value;
}

function optionalUnits(value: unknown): number | null {
  if (value === undefined || value === null) return null;
  if (typeof value === "number" && Number.isInteger(value)) return value;
  if (typeof value === "string" && /^-?[0-9]+$/.test(value)) return Number(value);
  throw new Error("units is invalid");
}

function optionalUnit(value: unknown): string | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") throw new Error("unit is invalid");
  return value;
}

export function parsePrepaidReceipt(data: unknown): PrepaidReceipt {
  if (!isRecord(data)) throw new Error("prepaid receipt is not an object");
  if (typeof data.debitId !== "string" || !UUID_RE.test(data.debitId)) {
    throw new Error("debitId is not a UUID");
  }
  if (typeof data.nonce !== "string" || !NONCE_RE.test(data.nonce)) {
    throw new Error("prepaid receipt nonce is invalid");
  }
  if (typeof data.amountSompi !== "string" || !POSITIVE_SOMPI_RE.test(data.amountSompi)) {
    throw new Error("amountSompi is invalid");
  }
  if (typeof data.balanceSompi !== "string" || !BALANCE_STR_RE.test(data.balanceSompi)) {
    throw new Error("balanceSompi is invalid");
  }
  if (data.status !== "debited" && data.status !== "refunded") {
    throw new Error("prepaid receipt status is invalid");
  }
  return {
    debitId: data.debitId,
    nonce: data.nonce,
    amountSompi: data.amountSompi,
    balanceSompi: data.balanceSompi,
    status: data.status,
    chargedSompi: optionalChargedSompi(data.chargedSompi),
    units: optionalUnits(data.units),
    unit: optionalUnit(data.unit),
    receipt: data.receipt === undefined ? null : data.receipt,
  };
}

export function prepaidReceiptFromHeader(value: string): PrepaidReceipt {
  return parsePrepaidReceipt(decodeHeaderJson(value));
}

export { PREPAID_BALANCE_READ_PURPOSE, PREPAID_REFUNDS_READ_PURPOSE };
