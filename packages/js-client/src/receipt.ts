/** kasgate-receipt-v1: RFC 8785 JCS, BIP-340 tagged-hash verify, and the signed receipt type. */

import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { ReceiptInvalid } from "./errors.js";
import { isRecord } from "./protocol.js";

export const RECEIPT_SCHEME = "kasgate-receipt-v1";
export const RECEIPT_TAG = "KasGate-Receipt-v1";

const HEX32_RE = /^[0-9a-f]{64}$/;
const HEX64_RE = /^[0-9a-f]{128}$/;
const SETTLED_AT_RE = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$/;
const TXID_RE = /^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;

export const CANONICAL_RECEIPT_FIELDS = [
  "endpoint_slug",
  "key_id",
  "request_sha256",
  "response_sha256",
  "response_status",
  "scheme",
  "settled_at",
  "txid",
] as const;

export interface DeliveryReceipt {
  endpoint_slug: string;
  key_id: string;
  request_sha256: string;
  response_sha256: string;
  response_status: number;
  scheme: typeof RECEIPT_SCHEME;
  settled_at: string;
  txid: string;
  gateway_signature: string;
}

export interface ReceiptSigningPubkey {
  key_id: string;
  pubkey: string;
  valid_from: string;
  valid_until: string | null;
}

export function taggedHash(tag: string, message: Uint8Array): Uint8Array {
  const digest = sha256(utf8ToBytes(tag));
  const input = new Uint8Array(digest.length * 2 + message.length);
  input.set(digest, 0);
  input.set(digest, digest.length);
  input.set(message, digest.length * 2);
  return sha256(input);
}

function jcsString(text: string): string {
  let out = '"';
  for (const ch of text) {
    const code = ch.codePointAt(0) ?? 0;
    if (ch === '"') out += '\\"';
    else if (ch === "\\") out += "\\\\";
    else if (ch === "\b") out += "\\b";
    else if (ch === "\f") out += "\\f";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (code < 0x20) out += `\\u${code.toString(16).padStart(4, "0")}`;
    else out += ch;
  }
  return `${out}"`;
}

export function jcsDumps(value: unknown): Uint8Array {
  return utf8ToBytes(jcs(value));
}

function jcs(value: unknown): string {
  if (value === null) return "null";
  if (value === true) return "true";
  if (value === false) return "false";
  if (typeof value === "string") return jcsString(value);
  if (typeof value === "number") {
    if (!Number.isInteger(value)) throw new TypeError("JCS receipts do not use floating-point numbers");
    return String(value);
  }
  if (Array.isArray(value)) return `[${value.map(jcs).join(",")}]`;
  if (isRecord(value)) {
    const keys = Object.keys(value).sort((a, b) => {
      const left = new TextEncoder().encode(a);
      const right = new TextEncoder().encode(b);
      // RFC 8785 sorts by UTF-16 code units; ASCII keys compare as UTF-8/UTF-16 identically.
      return a < b ? -1 : a > b ? 1 : 0;
    });
    const parts = keys.map((key) => `${jcsString(key)}:${jcs(value[key])}`);
    return `{${parts.join(",")}}`;
  }
  throw new TypeError("unsupported JCS type");
}

export function requestSha256(method: string, target: string, rawBody: Uint8Array): string {
  const bodyDigest = bytesToHex(sha256(rawBody));
  return bytesToHex(sha256(utf8ToBytes(`${method.toUpperCase()}\n${target}\n${bodyDigest}`)));
}

export function canonicalReceipt(receipt: DeliveryReceipt): Record<string, string | number> {
  return {
    endpoint_slug: receipt.endpoint_slug,
    key_id: receipt.key_id,
    request_sha256: receipt.request_sha256,
    response_sha256: receipt.response_sha256,
    response_status: receipt.response_status,
    scheme: receipt.scheme,
    settled_at: receipt.settled_at,
    txid: receipt.txid,
  };
}

export function parseDeliveryReceipt(value: unknown): DeliveryReceipt {
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch (err) {
      throw new ReceiptInvalid(`receipt cannot be decoded: ${err instanceof Error ? err.message : String(err)}`);
    }
  }
  if (!isRecord(value)) throw new ReceiptInvalid("receipt cannot be decoded");
  if (value.scheme !== RECEIPT_SCHEME) throw new ReceiptInvalid(`scheme must be ${RECEIPT_SCHEME}`);
  if (typeof value.endpoint_slug !== "string" || value.endpoint_slug.length === 0) {
    throw new ReceiptInvalid("endpoint_slug is invalid");
  }
  if (typeof value.key_id !== "string" || !HEX32_RE.test(value.key_id)) {
    throw new ReceiptInvalid("key_id must be 32-byte lowercase hex");
  }
  if (typeof value.request_sha256 !== "string" || !HEX32_RE.test(value.request_sha256)) {
    throw new ReceiptInvalid("request_sha256 must be 32-byte lowercase hex");
  }
  if (typeof value.response_sha256 !== "string" || !HEX32_RE.test(value.response_sha256)) {
    throw new ReceiptInvalid("response_sha256 must be 32-byte lowercase hex");
  }
  if (typeof value.response_status !== "number" || !Number.isInteger(value.response_status)) {
    throw new ReceiptInvalid("response_status must be a JSON number");
  }
  if (typeof value.settled_at !== "string" || !SETTLED_AT_RE.test(value.settled_at)) {
    throw new ReceiptInvalid("settled_at must be RFC 3339 UTC with milliseconds and a Z suffix");
  }
  if (typeof value.txid !== "string" || !TXID_RE.test(value.txid)) {
    throw new ReceiptInvalid("txid must be a 64-hex tx id or prepaid:<debitId>");
  }
  if (typeof value.gateway_signature !== "string" || !HEX64_RE.test(value.gateway_signature)) {
    throw new ReceiptInvalid("gateway_signature must be 64-byte lowercase hex");
  }
  return {
    endpoint_slug: value.endpoint_slug,
    key_id: value.key_id,
    request_sha256: value.request_sha256,
    response_sha256: value.response_sha256,
    response_status: value.response_status,
    scheme: RECEIPT_SCHEME,
    settled_at: value.settled_at,
    txid: value.txid,
    gateway_signature: value.gateway_signature,
  };
}

function isPublishedKey(value: unknown): value is ReceiptSigningPubkey {
  return (
    isRecord(value) &&
    typeof value.key_id === "string" &&
    typeof value.pubkey === "string" &&
    typeof value.valid_from === "string" &&
    (value.valid_until === null || typeof value.valid_until === "string")
  );
}

function resolvePubkey(receipt: DeliveryReceipt, gatewayPubkey: string | ReceiptSigningPubkey | ReceiptSigningPubkey[]): Uint8Array {
  if (typeof gatewayPubkey === "string") {
    const key = gatewayPubkey.trim().toLowerCase();
    if (!HEX32_RE.test(key)) throw new ReceiptInvalid("gateway_pubkey must be 32-byte lowercase hex");
    return hexToBytes(key);
  }
  const entries = Array.isArray(gatewayPubkey) ? gatewayPubkey : [gatewayPubkey];
  if (!entries.every(isPublishedKey)) {
    throw new ReceiptInvalid("receipt_signing_pubkeys cannot be decoded");
  }
  const settled = Date.parse(receipt.settled_at);
  if (Number.isNaN(settled)) throw new ReceiptInvalid("settled_at is not RFC 3339");
  for (const entry of entries) {
    if (entry.key_id !== receipt.key_id) continue;
    const start = Date.parse(entry.valid_from);
    const until = entry.valid_until === null ? Number.POSITIVE_INFINITY : Date.parse(entry.valid_until);
    if (Number.isNaN(start) || Number.isNaN(until)) {
      throw new ReceiptInvalid("receipt signing key validity is not RFC 3339");
    }
    if (start <= settled && settled < until) {
      if (!HEX32_RE.test(entry.pubkey)) {
        throw new ReceiptInvalid("listed receipt signing pubkey is not 32-byte lowercase hex");
      }
      return hexToBytes(entry.pubkey);
    }
    throw new ReceiptInvalid("receipt settled_at is outside the signing key validity window");
  }
  throw new ReceiptInvalid("receipt key_id is not in receipt_signing_pubkeys");
}

export function verifyReceipt(
  receipt: unknown,
  rawBody: Uint8Array | ArrayBuffer | string,
  gatewayPubkey: string | ReceiptSigningPubkey | ReceiptSigningPubkey[],
): DeliveryReceipt {
  const parsed = parseDeliveryReceipt(receipt);
  const body =
    typeof rawBody === "string"
      ? utf8ToBytes(rawBody)
      : rawBody instanceof ArrayBuffer
        ? new Uint8Array(rawBody)
        : rawBody;
  const digest = bytesToHex(sha256(body));
  if (digest !== parsed.response_sha256) {
    throw new ReceiptInvalid(
      `response_sha256 ${parsed.response_sha256} does not match SHA-256 of the raw body ${digest}`,
    );
  }
  const pubkey = resolvePubkey(parsed, gatewayPubkey);
  const prehash = taggedHash(RECEIPT_TAG, jcsDumps(canonicalReceipt(parsed)));
  if (!schnorr.verify(hexToBytes(parsed.gateway_signature), prehash, pubkey)) {
    throw new ReceiptInvalid("gateway_signature is not a valid BIP-340 signature over the receipt");
  }
  return parsed;
}

/** Lock name, exported as an alias of `verifyReceipt`. */
export const verify_receipt = verifyReceipt;
