/**
 * kasgate-receipt-v1 / -v2: RFC 8785 JCS, BIP-340 tagged-hash verify, and the signed receipt type.
 *
 * v1 (tag `KasGate-Receipt-v1`) has no network field and was only ever issued on testnet-10, so it verifies only
 * for `network: "kaspa:testnet-10"`. v2 (tag `KasGate-Receipt-v2`) adds the signed `network` and an optional signed
 * `gateway_origin`; `verifyReceipt` requires `network` to equal the verifier's network (and the origin, when pinned).
 */

import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { ReceiptInvalid } from "./errors.js";
import { isRecord } from "./protocol.js";

export const RECEIPT_SCHEME = "kasgate-receipt-v1";
export const RECEIPT_TAG = "KasGate-Receipt-v1";
export const RECEIPT_SCHEME_V2 = "kasgate-receipt-v2";
export const RECEIPT_TAG_V2 = "KasGate-Receipt-v2";
export type ReceiptScheme = typeof RECEIPT_SCHEME | typeof RECEIPT_SCHEME_V2;
/** Networks a v2 receipt may be bound to. */
export const RECEIPT_NETWORKS: readonly string[] = Object.freeze(["kaspa:testnet-10", "kaspa:mainnet"]);
/** v1 receipts carry no network; they were only ever issued on testnet-10. */
export const V1_RECEIPT_NETWORK = "kaspa:testnet-10";
export const MAINNET_KUSDT_COVENANT_ID = "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3";
const GATEWAY_ORIGIN_RE = /^https?:\/\/[a-z0-9.-]+(?::[0-9]{1,5})?$/;

export function receiptTag(scheme: ReceiptScheme): string {
  return scheme === RECEIPT_SCHEME_V2 ? RECEIPT_TAG_V2 : RECEIPT_TAG;
}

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

export const CHANNEL_CANONICAL_RECEIPT_FIELDS = [
  "channel_id",
  "endpoint_slug",
  "key_id",
  "payment_kind",
  "request_sha256",
  "response_sha256",
  "response_status",
  "scheme",
  "sequence",
  "settled_at",
  "settled_sompi",
] as const;

export const PAYMENT_KIND_CHANNEL = "channel";

/** Signed kusdt_settlement block of a Testnet 10 kasgate-receipt-v2 kUSDT (KCC-20) settlement receipt. */
export interface KusdtSettlement {
  covenant_id: string;
  amount_units: number;
  decimals: 6;
  output_index: number;
  txid: string;
  network: "kaspa:testnet-10";
}

export interface DeliveryReceipt {
  endpoint_slug: string;
  key_id: string;
  request_sha256: string;
  response_sha256: string;
  response_status: number;
  scheme: ReceiptScheme;
  settled_at: string;
  txid: string;
  /** v2 only (signed). */
  network?: string;
  /** v2 only, optional (signed). */
  gateway_origin?: string;
  /** KasRelay (kaspa-node) proof-of-delivery binding, signed when present: byte length of the delivered body. */
  response_bytes?: number;
  /** Testnet 10 kUSDT (KCC-20) settlement proof block, v2 only, signed when present. */
  kusdt_settlement?: KusdtSettlement;
  gateway_signature: string;
}

/** Channel-paid kasgate-receipt-v1 / -v2. `txid` is not a field and must be absent from the input. */
export interface ChannelDeliveryReceipt {
  channel_id: string;
  endpoint_slug: string;
  key_id: string;
  payment_kind: typeof PAYMENT_KIND_CHANNEL;
  request_sha256: string;
  response_sha256: string;
  response_status: number;
  scheme: ReceiptScheme;
  /** v2 only (signed). */
  network?: string;
  /** v2 only, optional (signed). */
  gateway_origin?: string;
  /**
   * Voucher sequence. Stored as a JS Number and rejected if it exceeds
   * `Number.MAX_SAFE_INTEGER`.
   */
  sequence: number;
  settled_at: string;
  settled_sompi: bigint;
  /** KasRelay (kaspa-node) proof-of-delivery binding, signed when present: byte length of the delivered body. */
  response_bytes?: number;
  gateway_signature: string;
}

export type SignedReceipt = DeliveryReceipt | ChannelDeliveryReceipt;

/**
 * Bind parameters for a channel-paid receipt.
 *
 * `requestMethod`, `requestTarget` and `requestBody` must be the original paid
 * `/p/{slug}` request (method, path + query, body bytes). Never pass the
 * `GET /v1/receipts/channel:<channelId>:<sequence>` lookup URL: that fingerprint
 * will not match the signed `request_sha256`. A trailing empty `?` on the
 * target is dropped so the hash matches the gateway.
 */
export interface VerifyReceiptBind {
  channelId?: string;
  sequence?: number | bigint;
  settledSompi?: number | bigint;
  /** HTTP method of the original paid request, not the receipt lookup. */
  requestMethod?: string;
  /** Path + query of the original paid request, not the receipt lookup URL. */
  requestTarget?: string;
  /** Body of the original paid request, not the receipt lookup. */
  requestBody?: Uint8Array | ArrayBuffer | string;
  /**
   * The verifier's network: `kaspa:testnet-10` (default) or `kaspa:mainnet`. A v2 receipt must carry exactly this
   * network; a v1 receipt (no network field) is accepted only on testnet-10.
   */
  network?: string;
  /** Pin the gateway origin (e.g. `https://gw.example`); a v2 receipt must then carry exactly this origin. */
  gatewayOrigin?: string;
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
  if (typeof value === "bigint") {
    return value.toString();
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

function asUtf8Bytes(raw: Uint8Array | ArrayBuffer | string): Uint8Array {
  return typeof raw === "string" ? utf8ToBytes(raw) : raw instanceof ArrayBuffer ? new Uint8Array(raw) : raw;
}

/**
 * Gateway request target used in `requestSha256`: path + query, with an empty
 * query dropped. Matches `apps/gateway/app/receipts.py` `_request_sha256`.
 * `/p/foo?` hashes as `/p/foo`; `/p/foo?a=1` is unchanged.
 */
export function normalizeRequestTarget(target: string): string {
  const q = target.indexOf("?");
  if (q === -1) return target;
  const path = target.slice(0, q);
  const query = target.slice(q + 1);
  return query ? `${path}?${query}` : path;
}

/**
 * CONTRACTS request fingerprint: SHA-256 of `METHOD + "\n" + target + "\n" + sha256(rawBody)`.
 * `target` is normalized with {@link normalizeRequestTarget} so a trailing empty
 * `?` matches the gateway.
 */
export function requestSha256(
  method: string,
  target: string,
  rawBody: Uint8Array | ArrayBuffer | string,
): string {
  const bodyDigest = bytesToHex(sha256(asUtf8Bytes(rawBody)));
  const normalized = normalizeRequestTarget(target);
  return bytesToHex(sha256(utf8ToBytes(`${method.toUpperCase()}\n${normalized}\n${bodyDigest}`)));
}

function versionedFields(receipt: SignedReceipt): Record<string, string> {
  if (receipt.scheme !== RECEIPT_SCHEME_V2 || receipt.network === undefined) return {};
  return receipt.gateway_origin === undefined
    ? { network: receipt.network }
    : { network: receipt.network, gateway_origin: receipt.gateway_origin };
}

function responseBytesField(receipt: SignedReceipt): { response_bytes?: number } {
  return receipt.response_bytes === undefined ? {} : { response_bytes: receipt.response_bytes };
}

function kusdtSettlementField(receipt: DeliveryReceipt): { kusdt_settlement?: Record<string, string | number> } {
  if (receipt.kusdt_settlement === undefined) return {};
  return {
    kusdt_settlement: {
      amount_units: receipt.kusdt_settlement.amount_units,
      covenant_id: receipt.kusdt_settlement.covenant_id,
      decimals: receipt.kusdt_settlement.decimals,
      network: receipt.kusdt_settlement.network,
      output_index: receipt.kusdt_settlement.output_index,
      txid: receipt.kusdt_settlement.txid,
    },
  };
}

export function canonicalReceipt(receipt: DeliveryReceipt): Record<string, unknown> {
  return {
    endpoint_slug: receipt.endpoint_slug,
    key_id: receipt.key_id,
    request_sha256: receipt.request_sha256,
    response_sha256: receipt.response_sha256,
    response_status: receipt.response_status,
    scheme: receipt.scheme,
    settled_at: receipt.settled_at,
    txid: receipt.txid,
    ...versionedFields(receipt),
    ...responseBytesField(receipt),
    ...kusdtSettlementField(receipt),
  };
}

export function canonicalChannelReceipt(
  receipt: ChannelDeliveryReceipt,
): Record<string, string | number | bigint> {
  return {
    channel_id: receipt.channel_id,
    endpoint_slug: receipt.endpoint_slug,
    key_id: receipt.key_id,
    payment_kind: receipt.payment_kind,
    request_sha256: receipt.request_sha256,
    response_sha256: receipt.response_sha256,
    response_status: receipt.response_status,
    scheme: receipt.scheme,
    sequence: receipt.sequence,
    settled_at: receipt.settled_at,
    settled_sompi: receipt.settled_sompi,
    ...versionedFields(receipt),
    ...responseBytesField(receipt),
  };
}

/**
 * Collect top-level JSON number literals for `field`. Nested objects are ignored.
 * Exponent and fraction forms are rejected; duplicate top-level keys are rejected.
 */
function integerLiteralFromJson(raw: string, field: string): bigint | undefined {
  const literals = topLevelNumberLiterals(raw, field);
  if (literals.length > 1) {
    throw new ReceiptInvalid(`duplicate top-level ${field} key`);
  }
  if (literals.length === 0) return undefined;
  const literal = literals[0]!;
  if (!/^-?(0|[1-9][0-9]*)$/.test(literal)) {
    throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
  }
  return BigInt(literal);
}

function topLevelNumberLiterals(raw: string, field: string): string[] {
  const found: string[] = [];
  let i = 0;
  const skipWs = (): void => {
    while (i < raw.length && (raw[i] === " " || raw[i] === "\t" || raw[i] === "\n" || raw[i] === "\r")) i++;
  };
  const skipString = (): void => {
    i++;
    while (i < raw.length) {
      const c = raw[i++]!;
      if (c === '"') return;
      if (c === "\\") i++;
    }
  };
  const readNumber = (): { text: string; integer: boolean } => {
    const start = i;
    if (raw[i] === "-") i++;
    if (i >= raw.length || raw[i]! < "0" || raw[i]! > "9") {
      throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
    }
    if (raw[i] === "0") i++;
    else while (i < raw.length && raw[i]! >= "0" && raw[i]! <= "9") i++;
    let integer = true;
    if (raw[i] === ".") {
      integer = false;
      i++;
      while (i < raw.length && raw[i]! >= "0" && raw[i]! <= "9") i++;
    }
    if (raw[i] === "e" || raw[i] === "E") {
      integer = false;
      i++;
      if (raw[i] === "+" || raw[i] === "-") i++;
      while (i < raw.length && raw[i]! >= "0" && raw[i]! <= "9") i++;
    }
    return { text: raw.slice(start, i), integer };
  };
  const skipValue = (): void => {
    skipWs();
    const c = raw[i];
    if (c === '"') {
      skipString();
      return;
    }
    if (c === "{") {
      i++;
      skipWs();
      if (raw[i] === "}") {
        i++;
        return;
      }
      while (i < raw.length) {
        skipWs();
        skipString();
        skipWs();
        i++; // ':'
        skipValue();
        skipWs();
        if (raw[i] === ",") {
          i++;
          continue;
        }
        if (raw[i] === "}") {
          i++;
          return;
        }
        break;
      }
      return;
    }
    if (c === "[") {
      i++;
      skipWs();
      if (raw[i] === "]") {
        i++;
        return;
      }
      while (i < raw.length) {
        skipValue();
        skipWs();
        if (raw[i] === ",") {
          i++;
          continue;
        }
        if (raw[i] === "]") {
          i++;
          return;
        }
        break;
      }
      return;
    }
    if (c === "t") {
      i += 4;
      return;
    }
    if (c === "f") {
      i += 5;
      return;
    }
    if (c === "n") {
      i += 4;
      return;
    }
    readNumber();
  };
  skipWs();
  if (raw[i] !== "{") return found;
  i++;
  skipWs();
  if (raw[i] === "}") return found;
  while (i < raw.length) {
    skipWs();
    if (raw[i] !== '"') break;
    const keyStart = i;
    skipString();
    const key = JSON.parse(raw.slice(keyStart, i)) as string;
    skipWs();
    if (raw[i] !== ":") break;
    i++;
    skipWs();
    const ch = raw[i];
    if (key === field && ch !== undefined && ((ch >= "0" && ch <= "9") || ch === "-")) {
      const number = readNumber();
      if (!number.integer) {
        throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
      }
      found.push(number.text);
    } else {
      skipValue();
    }
    skipWs();
    if (raw[i] === ",") {
      i++;
      continue;
    }
    break;
  }
  return found;
}

function parsePositiveInteger(value: unknown, field: string, fromRaw?: bigint): bigint {
  if (typeof value === "string" && /^-?[0-9]+$/.test(value)) {
    // A JSON string is not the contracted shape; only raw JSON numbers are accepted.
    throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
  }
  if (fromRaw !== undefined) {
    if (fromRaw < 1n) throw new ReceiptInvalid(`${field} must be an integer >= 1`);
    if (typeof value === "number" && Number.isSafeInteger(value)) {
      if (fromRaw !== BigInt(value)) {
        throw new ReceiptInvalid(`${field} JSON integer literal does not match the parsed value`);
      }
    } else if (typeof value === "number") {
      if (Number(fromRaw.toString()) !== value) {
        throw new ReceiptInvalid(`${field} JSON integer literal does not match the parsed value`);
      }
    } else if (typeof value === "bigint") {
      if (fromRaw !== value) {
        throw new ReceiptInvalid(`${field} JSON integer literal does not match the parsed value`);
      }
    } else {
      throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
    }
    return fromRaw;
  }
  if (typeof value === "bigint") {
    if (value < 1n) throw new ReceiptInvalid(`${field} must be an integer >= 1`);
    return value;
  }
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value < 1) {
      throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
    }
    return BigInt(value);
  }
  throw new ReceiptInvalid(`${field} must be a JSON integer >= 1`);
}

/** `sequence` is a JS Number and is rejected if it exceeds `Number.MAX_SAFE_INTEGER`. */
function toSafeNumber(value: bigint, field: string): number {
  if (value > BigInt(Number.MAX_SAFE_INTEGER)) {
    throw new ReceiptInvalid(`${field} exceeds Number.MAX_SAFE_INTEGER`);
  }
  return Number(value);
}

function parseSharedReceiptFields(value: Record<string, unknown>): {
  scheme: ReceiptScheme;
  network?: string;
  gateway_origin?: string;
  endpoint_slug: string;
  key_id: string;
  request_sha256: string;
  response_sha256: string;
  response_status: number;
  settled_at: string;
  gateway_signature: string;
  response_bytes?: number;
} {
  if (value.scheme !== RECEIPT_SCHEME && value.scheme !== RECEIPT_SCHEME_V2) {
    throw new ReceiptInvalid(`scheme must be ${RECEIPT_SCHEME} or ${RECEIPT_SCHEME_V2}`);
  }
  const scheme: ReceiptScheme = value.scheme;
  const versioned: { network?: string; gateway_origin?: string } = {};
  if (scheme === RECEIPT_SCHEME) {
    if ("network" in value || "gateway_origin" in value) {
      throw new ReceiptInvalid("a kasgate-receipt-v1 carries no network or gateway_origin");
    }
  } else {
    if (typeof value.network !== "string" || !RECEIPT_NETWORKS.includes(value.network)) {
      throw new ReceiptInvalid("kasgate-receipt-v2 requires network kaspa:testnet-10 or kaspa:mainnet");
    }
    versioned.network = value.network;
    if ("gateway_origin" in value && value.gateway_origin !== null) {
      if (
        typeof value.gateway_origin !== "string" ||
        value.gateway_origin.length > 255 ||
        !GATEWAY_ORIGIN_RE.test(value.gateway_origin)
      ) {
        throw new ReceiptInvalid("gateway_origin must be a lowercase http(s) origin");
      }
      versioned.gateway_origin = value.gateway_origin;
    }
  }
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
  if (typeof value.gateway_signature !== "string" || !HEX64_RE.test(value.gateway_signature)) {
    throw new ReceiptInvalid("gateway_signature must be 64-byte lowercase hex");
  }
  const sized: { response_bytes?: number } = {};
  if ("response_bytes" in value && value.response_bytes !== undefined) {
    if (
      typeof value.response_bytes !== "number" ||
      !Number.isSafeInteger(value.response_bytes) ||
      value.response_bytes < 0
    ) {
      throw new ReceiptInvalid("response_bytes must be a non-negative JSON integer");
    }
    sized.response_bytes = value.response_bytes;
  }
  return {
    ...sized,
    scheme,
    ...versioned,
    endpoint_slug: value.endpoint_slug,
    key_id: value.key_id,
    request_sha256: value.request_sha256,
    response_sha256: value.response_sha256,
    response_status: value.response_status,
    settled_at: value.settled_at,
    gateway_signature: value.gateway_signature,
  };
}

function parseChannelDeliveryReceipt(value: Record<string, unknown>, rawJson?: string): ChannelDeliveryReceipt {
  if (value.payment_kind !== PAYMENT_KIND_CHANNEL) {
    throw new ReceiptInvalid("payment_kind must be 'channel' when present");
  }
  if ("txid" in value) {
    throw new ReceiptInvalid("channel receipt must not include txid");
  }
  const shared = parseSharedReceiptFields(value);
  if (typeof value.channel_id !== "string" || !HEX32_RE.test(value.channel_id)) {
    throw new ReceiptInvalid("channel_id must be 32-byte lowercase hex");
  }
  const sequenceRaw = rawJson !== undefined ? integerLiteralFromJson(rawJson, "sequence") : undefined;
  const settledRaw = rawJson !== undefined ? integerLiteralFromJson(rawJson, "settled_sompi") : undefined;
  const sequence = parsePositiveInteger(value.sequence, "sequence", sequenceRaw);
  const settledSompi = parsePositiveInteger(value.settled_sompi, "settled_sompi", settledRaw);
  return {
    ...shared,
    channel_id: value.channel_id,
    payment_kind: PAYMENT_KIND_CHANNEL,
    sequence: toSafeNumber(sequence, "sequence"),
    settled_sompi: settledSompi,
    gateway_signature: shared.gateway_signature,
  };
}

const KUSDT_SETTLEMENT_KEYS = new Set([
  "covenant_id",
  "amount_units",
  "decimals",
  "output_index",
  "txid",
  "network",
]);

function parseKusdtSettlement(value: unknown): KusdtSettlement {
  if (!isRecord(value)) {
    throw new ReceiptInvalid("kusdt_settlement must be a JSON object");
  }
  for (const key of Object.keys(value)) {
    if (!KUSDT_SETTLEMENT_KEYS.has(key)) {
      throw new ReceiptInvalid(`kusdt_settlement contains unexpected field ${key}`);
    }
  }
  if (typeof value.covenant_id !== "string" || !HEX32_RE.test(value.covenant_id)) {
    throw new ReceiptInvalid("kusdt_settlement.covenant_id must be 32-byte lowercase hex");
  }
  if (value.covenant_id === MAINNET_KUSDT_COVENANT_ID) {
    throw new ReceiptInvalid("mainnet kUSDT covenant_id is not allowed");
  }
  if (
    typeof value.amount_units !== "number" ||
    !Number.isSafeInteger(value.amount_units) ||
    value.amount_units < 1
  ) {
    throw new ReceiptInvalid("kusdt_settlement.amount_units must be a positive JSON integer");
  }
  if (typeof value.decimals !== "number" || value.decimals !== 6) {
    throw new ReceiptInvalid("kusdt_settlement.decimals must be 6");
  }
  if (
    typeof value.output_index !== "number" ||
    !Number.isSafeInteger(value.output_index) ||
    value.output_index < 0
  ) {
    throw new ReceiptInvalid("kusdt_settlement.output_index must be a non-negative JSON integer");
  }
  if (typeof value.txid !== "string" || !HEX32_RE.test(value.txid)) {
    throw new ReceiptInvalid("kusdt_settlement.txid must be 32-byte lowercase hex");
  }
  if (value.network !== "kaspa:testnet-10") {
    throw new ReceiptInvalid("kusdt_settlement.network must be kaspa:testnet-10");
  }
  return {
    covenant_id: value.covenant_id,
    amount_units: value.amount_units,
    decimals: 6,
    output_index: value.output_index,
    txid: value.txid,
    network: "kaspa:testnet-10",
  };
}

function parseOnchainDeliveryReceipt(value: Record<string, unknown>): DeliveryReceipt {
  const shared = parseSharedReceiptFields(value);
  if (typeof value.txid !== "string" || !TXID_RE.test(value.txid)) {
    throw new ReceiptInvalid("txid must be a 64-hex tx id or prepaid:<debitId>");
  }
  let kusdt: { kusdt_settlement?: KusdtSettlement } = {};
  if ("kusdt_settlement" in value && value.kusdt_settlement !== undefined) {
    // An explicit null is rejected by parseKusdtSettlement (the block is omitted when absent, never null).
    if (shared.scheme !== RECEIPT_SCHEME_V2) {
      throw new ReceiptInvalid("kusdt_settlement is only valid on kasgate-receipt-v2");
    }
    const parsed = parseKusdtSettlement(value.kusdt_settlement);
    if (parsed.network !== shared.network) {
      throw new ReceiptInvalid("kusdt_settlement.network must match receipt network");
    }
    if (parsed.txid !== value.txid) {
      throw new ReceiptInvalid("kusdt_settlement.txid must match receipt txid");
    }
    kusdt = { kusdt_settlement: parsed };
  }
  return {
    ...shared,
    ...kusdt,
    txid: value.txid,
    gateway_signature: shared.gateway_signature,
  };
}

export function parseDeliveryReceipt(value: unknown): SignedReceipt {
  let rawJson: string | undefined;
  if (typeof value === "string") {
    rawJson = value;
    try {
      value = JSON.parse(value);
    } catch (err) {
      throw new ReceiptInvalid(`receipt cannot be decoded: ${err instanceof Error ? err.message : String(err)}`);
    }
  }
  if (!isRecord(value)) throw new ReceiptInvalid("receipt cannot be decoded");
  if ("payment_kind" in value) {
    return parseChannelDeliveryReceipt(value, rawJson);
  }
  return parseOnchainDeliveryReceipt(value);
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

function resolvePubkey(receipt: SignedReceipt, gatewayPubkey: string | ReceiptSigningPubkey | ReceiptSigningPubkey[]): Uint8Array {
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

function checkExpectedChannel(receipt: ChannelDeliveryReceipt, bind: VerifyReceiptBind): void {
  if (bind.channelId !== undefined && receipt.channel_id !== bind.channelId) {
    throw new ReceiptInvalid(
      `channel_id ${receipt.channel_id} does not match the voucher covenant_id ${bind.channelId}`,
    );
  }
  if (bind.sequence !== undefined && BigInt(receipt.sequence) !== BigInt(bind.sequence)) {
    throw new ReceiptInvalid(
      `sequence ${receipt.sequence} does not match the voucher sequence ${bind.sequence}`,
    );
  }
  if (bind.settledSompi !== undefined && receipt.settled_sompi !== BigInt(bind.settledSompi)) {
    throw new ReceiptInvalid(
      `settled_sompi ${receipt.settled_sompi} does not match the voucher settled_sompi ${bind.settledSompi}`,
    );
  }
}

/** The network a receipt is bound to (v1: testnet-10, the only network v1 was issued on). */
export function receiptNetwork(receipt: SignedReceipt): string {
  return receipt.network ?? V1_RECEIPT_NETWORK;
}

/** Throw `ReceiptInvalid` unless the receipt is bound to `network` (and `gatewayOrigin`, when pinned). */
export function checkReceiptNetwork(receipt: SignedReceipt, network: string, gatewayOrigin?: string): void {
  if (!RECEIPT_NETWORKS.includes(network)) throw new ReceiptInvalid(`unsupported verifier network ${network}`);
  const bound = receiptNetwork(receipt);
  if (bound !== network) {
    if (receipt.scheme === RECEIPT_SCHEME) {
      throw new ReceiptInvalid(
        `kasgate-receipt-v1 has no network binding and is valid on ${V1_RECEIPT_NETWORK} only, not ${network}`,
      );
    }
    throw new ReceiptInvalid(`receipt network ${bound} differs from the expected network ${network}`);
  }
  if (gatewayOrigin !== undefined && receipt.scheme === RECEIPT_SCHEME_V2 && receipt.gateway_origin !== gatewayOrigin) {
    throw new ReceiptInvalid(
      `receipt gateway_origin ${String(receipt.gateway_origin)} differs from ${gatewayOrigin}`,
    );
  }
}

export function isChannelReceipt(receipt: SignedReceipt): receipt is ChannelDeliveryReceipt {
  return "payment_kind" in receipt;
}

export function pickHeaderOrTrailerReceipt(
  header: SignedReceipt | undefined,
  trailer: SignedReceipt | undefined,
): SignedReceipt | undefined {
  if (header !== undefined && trailer !== undefined) {
    if (
      header.gateway_signature !== trailer.gateway_signature ||
      bytesToHex(jcsDumps(isChannelReceipt(header) ? canonicalChannelReceipt(header) : canonicalReceipt(header))) !==
        bytesToHex(jcsDumps(isChannelReceipt(trailer) ? canonicalChannelReceipt(trailer) : canonicalReceipt(trailer)))
    ) {
      throw new ReceiptInvalid("X-KasGate-Receipt header and trailer disagree");
    }
    return header;
  }
  return header ?? trailer;
}

/**
 * Stateless kasgate-receipt-v1 / -v2 check: scheme, network binding, body SHA-256, JCS, tagged hash, BIP-340.
 *
 * `bind.network` is the network the caller expects (default `kaspa:testnet-10`). A v2 receipt must carry exactly
 * that network; a v1 receipt is accepted only on testnet-10, so a testnet receipt never verifies as a mainnet one.
 *
 * For a channel-paid receipt, `bind` must include the voucher fields and the
 * original paid request (`requestMethod`, `requestTarget`, `requestBody`).
 * Pass the method, path + query, and body of that paid call — never the
 * `GET /v1/receipts/channel:<channelId>:<sequence>` lookup URL.
 */
export function verifyReceipt(
  receipt: unknown,
  rawBody: Uint8Array | ArrayBuffer | string,
  gatewayPubkey: string | ReceiptSigningPubkey | ReceiptSigningPubkey[],
  bind: VerifyReceiptBind = {},
): SignedReceipt {
  const parsed = parseDeliveryReceipt(receipt);
  checkReceiptNetwork(parsed, bind.network ?? V1_RECEIPT_NETWORK, bind.gatewayOrigin);
  const expected =
    bind.channelId !== undefined || bind.sequence !== undefined || bind.settledSompi !== undefined;
  if (expected && !isChannelReceipt(parsed)) {
    throw new ReceiptInvalid("expected a channel-paid receipt");
  }
  if (isChannelReceipt(parsed)) {
    if (bind.channelId === undefined || bind.sequence === undefined || bind.settledSompi === undefined) {
      throw new ReceiptInvalid("channel-paid receipt requires channelId, sequence and settledSompi");
    }
    if (bind.requestMethod === undefined || bind.requestTarget === undefined || bind.requestBody === undefined) {
      throw new ReceiptInvalid("channel-paid receipt requires requestMethod, requestTarget and requestBody");
    }
    const expectedRequest = requestSha256(bind.requestMethod, bind.requestTarget, bind.requestBody);
    if (parsed.request_sha256 !== expectedRequest) {
      throw new ReceiptInvalid(
        `request_sha256 ${parsed.request_sha256} does not match the SHA-256 of the request ${expectedRequest}`,
      );
    }
    checkExpectedChannel(parsed, bind);
  }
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
  if (parsed.response_bytes !== undefined && parsed.response_bytes !== body.byteLength) {
    throw new ReceiptInvalid(
      "response_bytes " + parsed.response_bytes + " does not match the raw body length " + body.byteLength,
    );
  }
  const pubkey = resolvePubkey(parsed, gatewayPubkey);
  const canonical = isChannelReceipt(parsed) ? canonicalChannelReceipt(parsed) : canonicalReceipt(parsed);
  const prehash = taggedHash(receiptTag(parsed.scheme), jcsDumps(canonical));
  if (!schnorr.verify(hexToBytes(parsed.gateway_signature), prehash, pubkey)) {
    throw new ReceiptInvalid("gateway_signature is not a valid BIP-340 signature over the receipt");
  }
  return parsed;
}

/** Lock name, exported as an alias of `verifyReceipt`. */
export const verify_receipt = verifyReceipt;
