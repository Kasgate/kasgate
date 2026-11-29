/** Failed-delivery credit hints and signed credit status (CONTRACT v2.14). */

import {
  BALANCE_STR_RE,
  CREDIT_CHALLENGE_PATH,
  CREDITS_ACTION,
  DEFAULT_CREDIT_PAGE_BUDGET,
  HEADER_CREDIT,
  MAX_CREDIT_CURSOR_CHARS,
  MAX_CREDIT_HEADER_CHARS,
  MAX_CREDIT_PAGE_BUDGET,
  MAX_STATUS_CREDITS,
  NONCE_RE,
  SCHNORR_HEX_RE,
  SLUG_RE,
  SOMPI_STR_RE,
  TX_ID_RE,
  UUID_RE,
} from "./constants.js";
import { InvalidChallengeError } from "./errors.js";
import { buildPrepaidRefundMessage } from "./prepaid.js";
import { isRecord } from "./protocol.js";

export type CreditStatusKind = "hint" | "confirmed" | "unconfirmed" | "invalid";
export type ConfirmationBasis = "credit_id" | "increase" | "none";
export type CreditReason = "attempts_exhausted" | "window_expired";

export interface FailedDeliveryCreditHint {
  creditId: string;
  kind: "failed_delivery_credit";
  txId: string;
  merchantId: string;
  creditSompi: string;
  balanceSompi: string;
  reason: CreditReason;
}

export interface CreditConfirmation {
  confirmed: boolean;
  basis: ConfirmationBasis;
  creditedSompi: bigint | null;
  baselineCreditedSompi: bigint | null;
  httpStatus: number | null;
  errorCode: string | null;
  pagesRead: number | null;
  detail: string;
}

export interface CreditObservation {
  status: CreditStatusKind;
  hint: FailedDeliveryCreditHint | null;
  error: string | null;
  confirmation: CreditConfirmation | null;
}

export interface CreditStatusChallenge {
  nonce: string;
  message: string;
  action: "credits";
  slug: string;
  merchant_id: string;
  payer_address: string;
  amount_sompi: "0";
  refund_id: null;
  spendable_sompi?: string | null;
  refundable_sompi?: string | null;
  expires_at: string;
}

export interface CreditStatusRequest {
  nonce: string;
  signature: string;
  before?: string;
  limit?: number;
}

export interface BuyerCreditItem {
  credit_id: string;
  tx_id: string;
  slug: string;
  credit_sompi: bigint;
  shortfall_sompi: bigint;
  reason: CreditReason;
  created_at: string;
}

export interface BuyerCreditStatus {
  merchant_id: string;
  credited_sompi: bigint;
  credit_balance_sompi: bigint;
  refundable_sompi: bigint;
  credit_count: number;
  credits: BuyerCreditItem[];
  next_cursor: string | null;
}

function sompiString(value: unknown, allowZero: boolean): string {
  const re = allowZero ? BALANCE_STR_RE : SOMPI_STR_RE;
  if (typeof value !== "string" || !re.test(value)) {
    throw new Error("sompi must be a canonical decimal string");
  }
  return value;
}

export function parseCreditHeader(value: string | null | undefined): {
  hint: FailedDeliveryCreditHint | null;
  error: string | null;
} {
  if (value === null || value === undefined) return { hint: null, error: null };
  if (value.length > MAX_CREDIT_HEADER_CHARS) {
    return {
      hint: null,
      error: `X-KasGate-Credit is larger than ${MAX_CREDIT_HEADER_CHARS} characters and was ignored`,
    };
  }
  try {
    const raw = Buffer.from(value.trim(), "base64");
    if (raw.toString("base64") !== value.trim()) throw new Error("non-canonical base64");
    const data: unknown = JSON.parse(raw.toString("utf8"));
    return { hint: parseHint(data), error: null };
  } catch {
    return {
      hint: null,
      error: "X-KasGate-Credit is not a valid Base64 credit receipt and was ignored",
    };
  }
}

function parseHint(data: unknown): FailedDeliveryCreditHint {
  if (!isRecord(data)) throw new Error("credit hint is not an object");
  const keys = ["creditId", "kind", "txId", "merchantId", "creditSompi", "balanceSompi", "reason"];
  const own = Object.keys(data);
  if (own.length !== keys.length || keys.some((key) => !own.includes(key))) {
    throw new Error("credit hint has unexpected fields");
  }
  if (data.kind !== "failed_delivery_credit") throw new Error("unexpected kind");
  if (typeof data.creditId !== "string" || !UUID_RE.test(data.creditId)) throw new Error("creditId");
  if (typeof data.txId !== "string" || !TX_ID_RE.test(data.txId)) throw new Error("txId");
  if (typeof data.merchantId !== "string" || !UUID_RE.test(data.merchantId)) throw new Error("merchantId");
  if (typeof data.reason !== "string" || (data.reason !== "attempts_exhausted" && data.reason !== "window_expired")) {
    throw new Error("reason");
  }
  return {
    creditId: data.creditId,
    kind: "failed_delivery_credit",
    txId: data.txId,
    merchantId: data.merchantId,
    creditSompi: sompiString(data.creditSompi, false),
    balanceSompi: sompiString(data.balanceSompi, true),
    reason: data.reason,
  };
}

export function observeCredit(
  value: string | null | undefined,
  options: { statusCode: number; txId?: string; merchantSompi?: bigint },
): CreditObservation | null {
  const { hint, error } = parseCreditHeader(value);
  if (value === null || value === undefined) return null;
  if (hint === null) return { status: "invalid", hint: null, error, confirmation: null };
  let problem: string | null = null;
  if (options.statusCode < 500) {
    problem = `a credit hint arrived on an HTTP ${options.statusCode} answer; only failed (5xx) deliveries are credited`;
  } else if (options.txId !== undefined && hint.txId !== options.txId) {
    problem = "the credit hint names a different payment than the one settled for this call";
  } else if (options.merchantSompi !== undefined && BigInt(hint.creditSompi) !== options.merchantSompi) {
    problem = "the hinted credit differs from the merchant share of the settled payment";
  } else if (BigInt(hint.balanceSompi) < BigInt(hint.creditSompi)) {
    problem = "the hinted balance is smaller than the hinted credit";
  }
  if (problem !== null) return { status: "invalid", hint: null, error: problem, confirmation: null };
  return { status: "hint", hint, error: null, confirmation: null };
}

function parseCreditItem(value: unknown): BuyerCreditItem {
  if (!isRecord(value)) throw new Error("credit item is not an object");
  if (typeof value.credit_id !== "string" || !UUID_RE.test(value.credit_id)) throw new Error("credit_id");
  if (typeof value.tx_id !== "string" || !TX_ID_RE.test(value.tx_id)) throw new Error("tx_id");
  if (typeof value.slug !== "string" || !SLUG_RE.test(value.slug)) throw new Error("slug");
  if (typeof value.reason !== "string" || (value.reason !== "attempts_exhausted" && value.reason !== "window_expired")) {
    throw new Error("reason");
  }
  if (typeof value.created_at !== "string" || Number.isNaN(Date.parse(value.created_at))) throw new Error("created_at");
  return {
    credit_id: value.credit_id,
    tx_id: value.tx_id,
    slug: value.slug,
    credit_sompi: BigInt(sompiString(value.credit_sompi, true)),
    shortfall_sompi: BigInt(sompiString(value.shortfall_sompi, true)),
    reason: value.reason,
    created_at: value.created_at,
  };
}

export function parseBuyerCreditStatus(value: unknown, limit = MAX_STATUS_CREDITS): BuyerCreditStatus {
  if (!isRecord(value)) throw new Error("credit status is not an object");
  const keys = [
    "merchant_id",
    "credited_sompi",
    "credit_balance_sompi",
    "refundable_sompi",
    "credit_count",
    "credits",
    "next_cursor",
  ];
  const own = Object.keys(value);
  if (own.length !== keys.length || keys.some((key) => !own.includes(key))) {
    throw new Error("credit status has unexpected or missing fields");
  }
  if (typeof value.merchant_id !== "string" || !UUID_RE.test(value.merchant_id)) throw new Error("merchant_id");
  if (typeof value.credit_count !== "number" || !Number.isInteger(value.credit_count) || value.credit_count < 0) {
    throw new Error("credit_count");
  }
  if (!Array.isArray(value.credits) || value.credits.length > Math.min(limit, MAX_STATUS_CREDITS)) {
    throw new Error("credits page is too large");
  }
  const credits = value.credits.map(parseCreditItem);
  if (value.credit_count < credits.length) throw new Error("credit_count is smaller than the number of credits listed");
  if (new Set(credits.map((item) => item.credit_id)).size !== credits.length) {
    throw new Error("a credit_id is listed twice");
  }
  let next: string | null = null;
  if (value.next_cursor !== null) {
    if (
      typeof value.next_cursor !== "string" ||
      value.next_cursor.length < 1 ||
      value.next_cursor.length > MAX_CREDIT_CURSOR_CHARS
    ) {
      throw new Error("next_cursor is invalid");
    }
    next = value.next_cursor;
    if (credits.length === 0) throw new Error("next_cursor on a page without credits");
  }
  return {
    merchant_id: value.merchant_id,
    credited_sompi: BigInt(sompiString(value.credited_sompi, true)),
    credit_balance_sompi: BigInt(sompiString(value.credit_balance_sompi, true)),
    refundable_sompi: BigInt(sompiString(value.refundable_sompi, true)),
    credit_count: value.credit_count,
    credits,
    next_cursor: next,
  };
}

export function parseCreditStatusChallenge(value: unknown): CreditStatusChallenge {
  if (!isRecord(value)) throw new Error("credits challenge is not an object");
  if (typeof value.nonce !== "string" || !NONCE_RE.test(value.nonce)) throw new Error("nonce");
  if (typeof value.message !== "string") throw new Error("message");
  if (value.action !== "credits") throw new Error("action must be credits");
  if (typeof value.slug !== "string" || !SLUG_RE.test(value.slug)) throw new Error("slug");
  if (typeof value.merchant_id !== "string" || !UUID_RE.test(value.merchant_id)) throw new Error("merchant_id");
  if (typeof value.payer_address !== "string") throw new Error("payer_address");
  if (value.amount_sompi !== "0") throw new Error("amount_sompi must be \"0\"");
  if (value.refund_id !== null && value.refund_id !== undefined) throw new Error("refund_id must be null");
  if (typeof value.expires_at !== "string" || Number.isNaN(Date.parse(value.expires_at))) throw new Error("expires_at");
  return {
    nonce: value.nonce,
    message: value.message,
    action: "credits",
    slug: value.slug,
    merchant_id: value.merchant_id,
    payer_address: value.payer_address,
    amount_sompi: "0",
    refund_id: null,
    spendable_sompi: typeof value.spendable_sompi === "string" ? value.spendable_sompi : null,
    refundable_sompi: typeof value.refundable_sompi === "string" ? value.refundable_sompi : null,
    expires_at: value.expires_at,
  };
}

export function validateCreditStatusRequest(before?: string, limit?: number): void {
  if (before !== undefined && (before.length < 1 || before.length > MAX_CREDIT_CURSOR_CHARS)) {
    throw new Error("before cursor is invalid");
  }
  if (limit !== undefined && (!Number.isInteger(limit) || limit < 1 || limit > MAX_STATUS_CREDITS)) {
    throw new Error("limit is invalid");
  }
}

export function creditStatusRequestBody(request: CreditStatusRequest): Record<string, string | number> {
  if (!NONCE_RE.test(request.nonce) || !SCHNORR_HEX_RE.test(request.signature)) {
    throw new Error("credit status request is malformed");
  }
  validateCreditStatusRequest(request.before, request.limit);
  const body: Record<string, string | number> = { nonce: request.nonce, signature: request.signature };
  if (request.before !== undefined) body.before = request.before;
  if (request.limit !== undefined) body.limit = request.limit;
  return body;
}

export function validateCreditChallenge(
  challenge: CreditStatusChallenge,
  input: { domain: string; address: string; slug: string; now?: Date },
): void {
  if (challenge.payer_address !== input.address || challenge.slug !== input.slug) {
    throw new InvalidChallengeError("credits challenge is for another payer or endpoint");
  }
  const expires = Date.parse(challenge.expires_at);
  if (Number.isNaN(expires) || expires <= (input.now ?? new Date()).getTime()) {
    throw new InvalidChallengeError("credits challenge has already expired");
  }
  const expected = buildPrepaidRefundMessage({
    domain: input.domain,
    action: CREDITS_ACTION,
    address: input.address,
    merchantId: challenge.merchant_id,
    amountSompi: 0n,
    refundId: null,
    nonce: challenge.nonce,
    expiresAt: challenge.expires_at,
  });
  if (challenge.message !== expected) {
    throw new InvalidChallengeError("credits challenge text does not match the request; refusing to sign it");
  }
}

export function judgeCredit(
  hint: FailedDeliveryCreditHint,
  status: BuyerCreditStatus,
  options: {
    slug?: string;
    baselineCreditedSompi?: bigint;
    credits?: BuyerCreditItem[];
    complete?: boolean;
    pagesRead?: number;
  } = {},
): CreditConfirmation {
  const credited = status.credited_sompi;
  const amount = BigInt(hint.creditSompi);
  const items = options.credits ?? status.credits;
  const complete =
    options.complete ?? (status.next_cursor === null && status.credit_count <= items.length);
  const no = (detail: string): CreditConfirmation => ({
    confirmed: false,
    basis: "none",
    creditedSompi: credited,
    baselineCreditedSompi: options.baselineCreditedSompi ?? null,
    httpStatus: null,
    errorCode: null,
    pagesRead: options.pagesRead ?? null,
    detail,
  });
  if (status.merchant_id !== hint.merchantId) {
    return no("the credit status belongs to a different merchant than the hint");
  }
  const item = items.find((entry) => entry.credit_id === hint.creditId);
  if (item !== undefined) {
    if (item.tx_id !== hint.txId) {
      return no("the gateway lists this credit_id for another payment than the hinted txId");
    }
    if (item.credit_sompi !== amount) {
      return no(
        `the gateway lists this payment with a credit of ${item.credit_sompi} sompi, not the hinted ${amount}`,
      );
    }
    if (item.reason !== hint.reason) {
      return no(`the gateway lists this payment with reason ${item.reason}, not the hinted ${hint.reason}`);
    }
    if (options.slug !== undefined && item.slug !== options.slug) {
      return no(`the gateway lists this payment at endpoint ${item.slug}, not ${options.slug}`);
    }
    return {
      confirmed: true,
      basis: "credit_id",
      creditedSompi: credited,
      baselineCreditedSompi: options.baselineCreditedSompi ?? null,
      httpStatus: null,
      errorCode: null,
      pagesRead: options.pagesRead ?? null,
      detail: `the signed credit status lists this credit_id and payment with a credit of ${amount} sompi`,
    };
  }
  if (items.some((entry) => entry.tx_id === hint.txId)) {
    return no("the gateway lists this payment under another credit_id than the hinted creditId");
  }
  if (complete) return no("the signed credit status lists no credit for this payment");
  const seen = items.length;
  if (options.baselineCreditedSompi === undefined) {
    return no(
      `this payment is not among the ${seen} of ${status.credit_count} credits read and no earlier credited_sompi was given to compare with`,
    );
  }
  const grew = credited - options.baselineCreditedSompi;
  if (grew >= amount) {
    return {
      confirmed: true,
      basis: "increase",
      creditedSompi: credited,
      baselineCreditedSompi: options.baselineCreditedSompi,
      httpStatus: null,
      errorCode: null,
      pagesRead: options.pagesRead ?? null,
      detail: `this payment is not among the ${seen} of ${status.credit_count} credits read; credited_sompi grew by ${grew} sompi since the baseline (hint: ${amount})`,
    };
  }
  return no(`credited_sompi grew by ${grew} sompi since the baseline, less than the hinted ${amount}`);
}

export { CREDIT_CHALLENGE_PATH, DEFAULT_CREDIT_PAGE_BUDGET, HEADER_CREDIT, MAX_CREDIT_PAGE_BUDGET, MAX_STATUS_CREDITS };
