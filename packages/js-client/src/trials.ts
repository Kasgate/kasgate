/** CONTRACT v2.12 free trial calls. */

import {
  HEADER_TRIAL_CALL,
  HEADER_TRIAL_OFFER,
  HEADER_TRIAL_RECEIPT,
  NONCE_RE,
  SCHNORR_HEX_RE,
  TRIAL_CALL_PURPOSE,
  TRIAL_SCHEME,
  UUID_RE,
} from "./constants.js";
import { InvalidChallengeError } from "./errors.js";
import { decodeHeaderJson, encodeHeader, isRecord } from "./protocol.js";

export interface TrialOffer {
  scheme: typeof TRIAL_SCHEME;
  freeTrialCalls: number;
  challengeUrl: string;
  statusUrl: string;
}

export interface TrialChallenge {
  nonce: string;
  message: string;
  slug: string;
  merchant_id: string;
  payer_address: string;
  method: string;
  path: string;
  body_hash: string;
  free_trial_calls: number;
  calls_used: number;
  remaining: number;
  expires_at: string;
}

export interface TrialCallHeader {
  nonce: string;
  signature: string;
}

export interface TrialReceipt {
  trialCallId: string;
  nonce: string;
  limit: number;
  remaining: number;
  status: "used" | "refunded";
}

export interface TrialStatus {
  slug: string;
  merchant_id: string;
  payer_address: string;
  free_trial_calls: number;
  calls_used: number;
  remaining: number;
}

export function trialOfferFromHeader(value: string): TrialOffer {
  const data = decodeHeaderJson(value);
  if (!isRecord(data)) throw new Error("trial offer is not an object");
  if (data.scheme !== TRIAL_SCHEME) throw new Error("trial offer scheme is not kasgate-trial-v1");
  if (typeof data.freeTrialCalls !== "number" || !Number.isInteger(data.freeTrialCalls) || data.freeTrialCalls < 1 || data.freeTrialCalls > 100) {
    throw new Error("freeTrialCalls must be an integer in 1..100");
  }
  if (typeof data.challengeUrl !== "string" || typeof data.statusUrl !== "string") {
    throw new Error("trial offer is missing challengeUrl or statusUrl");
  }
  return {
    scheme: TRIAL_SCHEME,
    freeTrialCalls: data.freeTrialCalls,
    challengeUrl: data.challengeUrl,
    statusUrl: data.statusUrl,
  };
}

export function trialCallToHeader(header: TrialCallHeader): string {
  if (!NONCE_RE.test(header.nonce) || !SCHNORR_HEX_RE.test(header.signature)) {
    throw new Error("trial call header is malformed");
  }
  return encodeHeader({ nonce: header.nonce, signature: header.signature });
}

export function trialReceiptFromHeader(value: string): TrialReceipt {
  const data = decodeHeaderJson(value);
  if (!isRecord(data)) throw new Error("trial receipt is not an object");
  if (typeof data.trialCallId !== "string" || !UUID_RE.test(data.trialCallId)) {
    throw new Error("trialCallId is not a UUID");
  }
  if (typeof data.nonce !== "string" || !NONCE_RE.test(data.nonce)) {
    throw new Error("trial receipt nonce is invalid");
  }
  if (typeof data.limit !== "number" || data.limit < 0 || typeof data.remaining !== "number" || data.remaining < 0) {
    throw new Error("trial receipt limit/remaining is invalid");
  }
  if (data.status !== "used" && data.status !== "refunded") {
    throw new Error("trial receipt status is invalid");
  }
  return {
    trialCallId: data.trialCallId,
    nonce: data.nonce,
    limit: data.limit,
    remaining: data.remaining,
    status: data.status,
  };
}

export function parseTrialStatus(value: unknown): TrialStatus {
  if (!isRecord(value)) throw new Error("trial status is not an object");
  for (const key of ["slug", "merchant_id", "payer_address"] as const) {
    if (typeof value[key] !== "string") throw new Error(`trial status missing ${key}`);
  }
  if (typeof value.merchant_id !== "string" || !UUID_RE.test(value.merchant_id)) {
    throw new Error("trial status merchant_id is not a UUID");
  }
  for (const key of ["free_trial_calls", "calls_used", "remaining"] as const) {
    if (typeof value[key] !== "number" || !Number.isInteger(value[key]) || (value[key] as number) < 0) {
      throw new Error(`trial status ${key} is invalid`);
    }
  }
  return {
    slug: value.slug as string,
    merchant_id: value.merchant_id,
    payer_address: value.payer_address as string,
    free_trial_calls: value.free_trial_calls as number,
    calls_used: value.calls_used as number,
    remaining: value.remaining as number,
  };
}

export function parseTrialChallenge(value: unknown): TrialChallenge {
  if (!isRecord(value)) throw new Error("trial challenge is not an object");
  if (typeof value.nonce !== "string" || !NONCE_RE.test(value.nonce)) throw new Error("trial challenge nonce is invalid");
  if (typeof value.message !== "string" || typeof value.slug !== "string") throw new Error("trial challenge is incomplete");
  if (typeof value.merchant_id !== "string" || !UUID_RE.test(value.merchant_id)) {
    throw new Error("trial challenge merchant_id is not a UUID");
  }
  for (const key of ["payer_address", "method", "path", "body_hash", "expires_at"] as const) {
    if (typeof value[key] !== "string") throw new Error(`trial challenge missing ${key}`);
  }
  for (const key of ["free_trial_calls", "calls_used", "remaining"] as const) {
    if (typeof value[key] !== "number" || !Number.isInteger(value[key]) || (value[key] as number) < 0) {
      throw new Error(`trial challenge ${key} is invalid`);
    }
  }
  if (Number.isNaN(Date.parse(value.expires_at as string))) throw new Error("trial challenge expires_at is invalid");
  return {
    nonce: value.nonce,
    message: value.message,
    slug: value.slug,
    merchant_id: value.merchant_id,
    payer_address: value.payer_address as string,
    method: value.method as string,
    path: value.path as string,
    body_hash: value.body_hash as string,
    free_trial_calls: value.free_trial_calls as number,
    calls_used: value.calls_used as number,
    remaining: value.remaining as number,
    expires_at: value.expires_at as string,
  };
}

export function formatExpiresAt(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) throw new InvalidChallengeError("invalid expires_at");
  // Match Python datetime.isoformat() for timezone-aware UTC values: 2026-11-29T07:13:00+00:00
  // Preserve the original string when it already matches what we would emit, so a gateway
  // that includes microseconds or 'Z' can still pass if we compare against the rebuilt form
  // built from the same timestamp fields the challenge carried.
  const ms = date.getUTCMilliseconds();
  const frac = ms === 0 ? "" : `.${iso.split(".")[1]?.replace(/Z$|[+-]\d\d:\d\d$/, "") ?? String(ms).padStart(3, "0")}`;
  const stamp =
    `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, "0")}-` +
    `${String(date.getUTCDate()).padStart(2, "0")}T${String(date.getUTCHours()).padStart(2, "0")}:` +
    `${String(date.getUTCMinutes()).padStart(2, "0")}:${String(date.getUTCSeconds()).padStart(2, "0")}` +
    `${frac}+00:00`;
  // Prefer the original text when it is an equivalent encoding of the same instant
  // (the gateway's message uses its own isoformat, which we must match byte for byte).
  return iso.includes("Z") || iso.endsWith("+00:00") || iso.endsWith("-00:00") ? iso.replace(/Z$/, "+00:00").replace(/-00:00$/, "+00:00") : stamp;
}

export function buildTrialCallMessage(input: {
  domain: string;
  address: string;
  merchantId: string;
  slug: string;
  method: string;
  path: string;
  bodyHash: string;
  nonce: string;
  expiresAt: string;
}): string {
  return [
    "KasGate",
    `Domain: ${input.domain}`,
    `Purpose: ${TRIAL_CALL_PURPOSE}`,
    `Address: ${input.address}`,
    `Merchant: ${input.merchantId}`,
    `Endpoint: ${input.slug}`,
    `Method: ${input.method}`,
    `Path: ${input.path}`,
    `Body-Hash: ${input.bodyHash}`,
    `Nonce: ${input.nonce}`,
    `Expires: ${formatExpiresAt(input.expiresAt)}`,
  ].join("\n");
}

export function validateTrialChallenge(
  challenge: TrialChallenge,
  input: {
    domain: string;
    address: string;
    slug: string;
    method: string;
    path: string;
    bodyHash: string;
    now?: Date;
  },
): void {
  if (
    challenge.payer_address !== input.address ||
    challenge.slug !== input.slug ||
    challenge.method !== input.method ||
    challenge.path !== input.path ||
    challenge.body_hash !== input.bodyHash
  ) {
    throw new InvalidChallengeError("trial challenge is for another payer, endpoint, method, path or body");
  }
  const expires = Date.parse(challenge.expires_at);
  if (Number.isNaN(expires) || expires <= (input.now ?? new Date()).getTime()) {
    throw new InvalidChallengeError("trial challenge has already expired");
  }
  const expected = buildTrialCallMessage({
    domain: input.domain,
    address: input.address,
    merchantId: challenge.merchant_id,
    slug: input.slug,
    method: input.method,
    path: input.path,
    bodyHash: input.bodyHash,
    nonce: challenge.nonce,
    expiresAt: challenge.expires_at,
  });
  if (challenge.message !== expected) {
    throw new InvalidChallengeError("trial challenge text does not match the request; refusing to sign it");
  }
}

export function hasTrialOffer(headers: Headers): boolean {
  return headers.has(HEADER_TRIAL_OFFER);
}

export { HEADER_TRIAL_CALL, HEADER_TRIAL_OFFER, HEADER_TRIAL_RECEIPT };
