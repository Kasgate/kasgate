/**
 * kasgate-private-402-v1 (Phase 4A): envelope format, key derivation and AAD.
 *
 * Request envelopes are encrypted to the seller's X25519 public key. Response
 * envelopes use an HPKE Auth-style construction: only the holder of the
 * seller's X25519 private key can produce a response the buyer accepts.
 * Primitives: X25519, HKDF-SHA256, ChaCha20-Poly1305. Testnet-10 only.
 *
 * Nothing in this module logs. Keys, envelopes and plaintext stay in memory.
 */

import { chacha20poly1305 } from "@noble/ciphers/chacha.js";
import { x25519 } from "@noble/curves/ed25519.js";
import { hkdf } from "@noble/hashes/hkdf.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, randomBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { PrivateEnvelopeError } from "./errors.js";
import { normalizeRequestTarget } from "./receipt.js";

export const PRIVATE402_SCHEME = "kasgate-private-402-v1";
export const PRIVATE402_VERSION = 1;
export const HEADER_ENCRYPTED = "X-KasGate-Encrypted";
export const HEADER_REQUEST_TARGET = "X-KasGate-Request-Target";
export const HEADER_PRIVATE_INDEX = "X-KasGate-Private-Index";
export const ENCRYPTED_CONTENT_TYPE = "application/kasgate-encrypted+json";

const INFO_REQ = utf8ToBytes(PRIVATE402_SCHEME + " req");
const INFO_RESP = utf8ToBytes(PRIVATE402_SCHEME + " resp");
const KEY_BYTES = 32;
const NONCE_BYTES = 12;
const TAG_BYTES = 16;
const ENVELOPE_KEYS = new Set(["v", "kid", "epk", "n", "ct"]);
const HEX64_RE = /^[0-9a-f]{64}$/;
const KID_RE = /^[0-9a-f]{16}$/;
const B64URL_RE = /^[A-Za-z0-9_-]*$/;
const METHOD_RE = /^[A-Za-z]+$/;
/** upstream-status: a 3-digit decimal string from 100 to 599. */
const UPSTREAM_STATUS_RE = /^[1-5][0-9]{2}$/;
const B64URL_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
const B64URL_INDEX = new Map(Array.from(B64URL_ALPHABET, (ch, i) => [ch, i] as const));

/** The published `{v, pubkey, kid}` object (directory, catalog, 402). */
export interface Private402Key {
  v: 1;
  /** X25519 public key, 64 lowercase hex. */
  pubkey: string;
  /** First 16 lowercase hex chars of SHA-256 over the raw 32 pubkey bytes. */
  kid: string;
}

/** Decoded envelope. Binary fields are raw bytes. */
export interface PrivateEnvelope {
  v: 1;
  kid: string;
  /** Sender's ephemeral X25519 public key (request: the buyer's epk; response: the seller's rpk). */
  epk: Uint8Array;
  n: Uint8Array;
  /** Ciphertext followed by the 16-byte Poly1305 tag. */
  ct: Uint8Array;
}

/** Inner plaintext `{h, b}`. `upstreamStatus` is only valid in responses. */
export interface PrivatePlaintext {
  contentType: string | null;
  upstreamStatus: string | null;
  body: Uint8Array;
}

export type PrivateDirection = "req" | "resp";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function concat(...parts: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

function hexToBytesStrict(hex: string, label: string): Uint8Array {
  if (typeof hex !== "string" || !HEX64_RE.test(hex)) {
    throw new PrivateEnvelopeError(`${label} must be 64 lowercase hex characters`);
  }
  const out = new Uint8Array(32);
  for (let i = 0; i < 32; i += 1) out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return out;
}

function isBytes(value: unknown, length?: number): value is Uint8Array {
  return value instanceof Uint8Array && (length === undefined || value.length === length);
}

/** base64url without padding. */
export function b64urlEncode(bytes: Uint8Array): string {
  let out = "";
  let i = 0;
  for (; i + 3 <= bytes.length; i += 3) {
    const n = (bytes[i]! << 16) | (bytes[i + 1]! << 8) | bytes[i + 2]!;
    out += B64URL_ALPHABET[(n >> 18) & 63]! + B64URL_ALPHABET[(n >> 12) & 63]! +
      B64URL_ALPHABET[(n >> 6) & 63]! + B64URL_ALPHABET[n & 63]!;
  }
  const rest = bytes.length - i;
  if (rest === 1) {
    const n = bytes[i]! << 16;
    out += B64URL_ALPHABET[(n >> 18) & 63]! + B64URL_ALPHABET[(n >> 12) & 63]!;
  } else if (rest === 2) {
    const n = (bytes[i]! << 16) | (bytes[i + 1]! << 8);
    out += B64URL_ALPHABET[(n >> 18) & 63]! + B64URL_ALPHABET[(n >> 12) & 63]! + B64URL_ALPHABET[(n >> 6) & 63]!;
  }
  return out;
}

/**
 * Strict base64url decode: URL-safe alphabet only, no padding, no whitespace,
 * and canonical (unused trailing bits must be zero), so a byte string has
 * exactly one accepted encoding.
 */
export function b64urlDecode(text: string, label = "value"): Uint8Array {
  if (typeof text !== "string" || !B64URL_RE.test(text) || text.length % 4 === 1) {
    throw new PrivateEnvelopeError(`${label} is not base64url without padding`);
  }
  const out = new Uint8Array(Math.floor((text.length * 3) / 4));
  let bits = 0;
  let acc = 0;
  let o = 0;
  for (const ch of text) {
    acc = ((acc << 6) | B64URL_INDEX.get(ch)!) & 0xffff;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out[o++] = (acc >> bits) & 0xff;
    }
  }
  if (bits > 0 && (acc & ((1 << bits) - 1)) !== 0) {
    throw new PrivateEnvelopeError(`${label} is not canonical base64url`);
  }
  return out;
}

/** kid = first 16 lowercase hex chars of SHA-256 over the raw 32 pubkey bytes (not over the hex string). */
export function private402Kid(pubkey: Uint8Array | string): string {
  const raw = typeof pubkey === "string" ? hexToBytesStrict(pubkey, "pubkey") : pubkey;
  if (!isBytes(raw, KEY_BYTES)) throw new PrivateEnvelopeError("pubkey must be 32 bytes");
  return bytesToHex(sha256(raw)).slice(0, 16);
}

/** Validate a published private402 object: v is the number 1, a 32-byte pubkey, and the kid derived from it. */
export function parsePrivate402Key(value: unknown): Private402Key {
  if (!isRecord(value)) throw new PrivateEnvelopeError("private402 must be an object");
  if (typeof value.v !== "number" || value.v !== PRIVATE402_VERSION) {
    throw new PrivateEnvelopeError("private402.v must be the JSON number 1");
  }
  if (typeof value.pubkey !== "string" || !HEX64_RE.test(value.pubkey)) {
    throw new PrivateEnvelopeError("private402.pubkey must be 64 lowercase hex characters (32 bytes)");
  }
  if (typeof value.kid !== "string" || !KID_RE.test(value.kid)) {
    throw new PrivateEnvelopeError("private402.kid must be 16 lowercase hex characters");
  }
  if (private402Kid(value.pubkey) !== value.kid) {
    throw new PrivateEnvelopeError("private402.kid is not the first 16 hex of SHA-256(pubkey)");
  }
  return { v: 1, pubkey: value.pubkey, kid: value.kid };
}

export function samePrivate402Key(a: Private402Key, b: Private402Key): boolean {
  return a.v === b.v && a.pubkey === b.pubkey && a.kid === b.kid;
}

/** Strict `X-KasGate-Encrypted: 1`. Any other value, including repeated copies, counts as absent. */
export function isEncrypted(headers: Headers): boolean {
  return headers.get(HEADER_ENCRYPTED) === "1";
}

function upperMethod(method: string): string {
  if (typeof method !== "string" || !METHOD_RE.test(method)) {
    throw new PrivateEnvelopeError("method must be an HTTP method of letters only");
  }
  return method.toUpperCase();
}

function aadTarget(target: string): string {
  if (typeof target !== "string" || !target.startsWith("/")) {
    throw new PrivateEnvelopeError("target must be a raw path+query starting with /");
  }
  return normalizeRequestTarget(target);
}

function statusText(status: number): string {
  if (typeof status !== "number" || !Number.isInteger(status) || status < 100 || status > 599) {
    throw new PrivateEnvelopeError("status must be an integer HTTP status");
  }
  return String(status);
}

function checkKid(kid: string): string {
  if (typeof kid !== "string" || !KID_RE.test(kid)) {
    throw new PrivateEnvelopeError("kid must be 16 lowercase hex characters");
  }
  return kid;
}

/** Request AAD: scheme, "req", METHOD, target, kid, joined by LF with no trailing LF. */
export function requestAad(method: string, target: string, kid: string): Uint8Array {
  return utf8ToBytes([PRIVATE402_SCHEME, "req", upperMethod(method), aadTarget(target), checkKid(kid)].join("\n"));
}

/** Response AAD: scheme, "resp", METHOD, target, kid, status, sha256(request envelope bytes) hex. */
export function responseAad(
  method: string,
  target: string,
  kid: string,
  status: number,
  requestEnvelopeSha256: string,
): Uint8Array {
  if (typeof requestEnvelopeSha256 !== "string" || !HEX64_RE.test(requestEnvelopeSha256)) {
    throw new PrivateEnvelopeError("request envelope sha256 must be 64 lowercase hex characters");
  }
  return utf8ToBytes(
    [
      PRIVATE402_SCHEME,
      "resp",
      upperMethod(method),
      aadTarget(target),
      checkKid(kid),
      statusText(status),
      requestEnvelopeSha256,
    ].join("\n"),
  );
}

function isAllZero(bytes: Uint8Array): boolean {
  let acc = 0;
  for (const b of bytes) acc |= b;
  return acc === 0;
}

/** X25519 that rejects an all-zero shared secret (a low-order peer key). Used for every DH. */
export function x25519Shared(secretKey: Uint8Array, publicKey: Uint8Array): Uint8Array {
  if (!isBytes(secretKey, KEY_BYTES)) throw new PrivateEnvelopeError("X25519 secret key must be 32 bytes");
  if (!isBytes(publicKey, KEY_BYTES)) throw new PrivateEnvelopeError("X25519 public key must be 32 bytes");
  let shared: Uint8Array;
  try {
    shared = x25519.getSharedSecret(secretKey, publicKey);
  } catch {
    throw new PrivateEnvelopeError("X25519 produced an all-zero shared secret");
  }
  if (isAllZero(shared)) throw new PrivateEnvelopeError("X25519 produced an all-zero shared secret");
  return shared;
}

export function x25519PublicKey(secretKey: Uint8Array): Uint8Array {
  if (!isBytes(secretKey, KEY_BYTES)) throw new PrivateEnvelopeError("X25519 secret key must be 32 bytes");
  return x25519.getPublicKey(secretKey);
}

/** key_req = HKDF-SHA256(shared, salt = epk || seller_pub, info = "kasgate-private-402-v1 req"), 32 bytes. */
export function requestKey(shared: Uint8Array, epk: Uint8Array, sellerPub: Uint8Array): Uint8Array {
  return hkdf(sha256, shared, concat(epk, sellerPub), INFO_REQ, 32);
}

/** key_resp = HKDF-SHA256(dh_ee || dh_se, salt = rpk || epk || seller_pub, info = "kasgate-private-402-v1 resp"), 32 bytes. */
export function responseKey(
  dhEe: Uint8Array,
  dhSe: Uint8Array,
  rpk: Uint8Array,
  epk: Uint8Array,
  sellerPub: Uint8Array,
): Uint8Array {
  return hkdf(sha256, concat(dhEe, dhSe), concat(rpk, epk, sellerPub), INFO_RESP, 32);
}

/** Serialize an envelope as the exact UTF-8 JSON bytes that go on the wire. */
export function encodeEnvelope(envelope: PrivateEnvelope): Uint8Array {
  return utf8ToBytes(
    JSON.stringify({
      v: PRIVATE402_VERSION,
      kid: checkKid(envelope.kid),
      epk: b64urlEncode(envelope.epk),
      n: b64urlEncode(envelope.n),
      ct: b64urlEncode(envelope.ct),
    }),
  );
}

export interface ParseEnvelopeOptions {
  /** Reject fields other than v, kid, epk, n, ct. The seller and the SDK do (default true); the gateway shape check does not. */
  rejectUnknownFields?: boolean;
}

/**
 * Parse and shape-check envelope bytes: v is the JSON number 1, a 16-hex kid,
 * epk 32 bytes, n 12 bytes, ct at least 16 bytes. When the only fault is an
 * unknown field, the thrown PrivateEnvelopeError carries the parsed envelope.
 */
export function parseEnvelope(raw: Uint8Array, options: ParseEnvelopeOptions = {}): PrivateEnvelope {
  const rejectUnknown = options.rejectUnknownFields ?? true;
  if (!isBytes(raw)) throw new PrivateEnvelopeError("envelope must be bytes");
  let data: unknown;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
  } catch {
    throw new PrivateEnvelopeError("envelope is not UTF-8 JSON");
  }
  if (!isRecord(data)) throw new PrivateEnvelopeError("envelope must be a JSON object");
  if (typeof data.v !== "number" || data.v !== PRIVATE402_VERSION) {
    throw new PrivateEnvelopeError("envelope v must be the JSON number 1");
  }
  if (typeof data.kid !== "string" || !KID_RE.test(data.kid)) {
    throw new PrivateEnvelopeError("envelope kid must be 16 lowercase hex characters");
  }
  for (const key of ["epk", "n", "ct"] as const) {
    if (typeof data[key] !== "string") throw new PrivateEnvelopeError(`envelope ${key} must be a string`);
  }
  const epk = b64urlDecode(data.epk as string, "envelope epk");
  const n = b64urlDecode(data.n as string, "envelope n");
  const ct = b64urlDecode(data.ct as string, "envelope ct");
  if (epk.length !== KEY_BYTES) throw new PrivateEnvelopeError("envelope epk must be 32 bytes");
  if (n.length !== NONCE_BYTES) throw new PrivateEnvelopeError("envelope n must be 12 bytes");
  if (ct.length < TAG_BYTES) throw new PrivateEnvelopeError("envelope ct must be at least 16 bytes");
  const envelope: PrivateEnvelope = { v: 1, kid: data.kid, epk, n, ct };
  if (rejectUnknown && Object.keys(data).some((key) => !ENVELOPE_KEYS.has(key))) {
    throw new PrivateEnvelopeError("envelope carries unknown fields", envelope);
  }
  return envelope;
}

/** Serialize the inner `{h, b}` plaintext. */
export function encodePlaintext(plain: PrivatePlaintext, direction: PrivateDirection): Uint8Array {
  const h: Record<string, string> = {};
  if (plain.contentType !== null) {
    if (typeof plain.contentType !== "string") throw new PrivateEnvelopeError("content-type must be a string");
    h["content-type"] = plain.contentType;
  }
  if (plain.upstreamStatus !== null) {
    if (direction !== "resp") throw new PrivateEnvelopeError("upstream-status is only valid in responses");
    if (typeof plain.upstreamStatus !== "string" || !UPSTREAM_STATUS_RE.test(plain.upstreamStatus)) {
      throw new PrivateEnvelopeError("upstream-status must be a 3-digit status string from 100 to 599");
    }
    h["upstream-status"] = plain.upstreamStatus;
  }
  if (!isBytes(plain.body)) throw new PrivateEnvelopeError("body must be bytes");
  return utf8ToBytes(JSON.stringify({ h, b: b64urlEncode(plain.body) }));
}

/** Parse the inner plaintext. `h` may hold only "content-type" (and "upstream-status" in responses), both strings. */
export function parsePlaintext(raw: Uint8Array, direction: PrivateDirection): PrivatePlaintext {
  let data: unknown;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
  } catch {
    throw new PrivateEnvelopeError("plaintext is not UTF-8 JSON");
  }
  if (!isRecord(data) || !isRecord(data.h) || typeof data.b !== "string") {
    throw new PrivateEnvelopeError("plaintext must be {h: object, b: string}");
  }
  if (Object.keys(data).some((key) => key !== "h" && key !== "b")) {
    throw new PrivateEnvelopeError("plaintext carries unknown fields");
  }
  const allowed = direction === "resp" ? ["content-type", "upstream-status"] : ["content-type"];
  for (const [key, value] of Object.entries(data.h)) {
    if (!allowed.includes(key)) throw new PrivateEnvelopeError(`plaintext h carries an unknown key ${JSON.stringify(key)}`);
    if (typeof value !== "string") throw new PrivateEnvelopeError(`plaintext h ${key} must be a string`);
  }
  const upstream = data.h["upstream-status"];
  if (typeof upstream === "string" && !UPSTREAM_STATUS_RE.test(upstream)) {
    throw new PrivateEnvelopeError("plaintext h upstream-status must be a 3-digit status string from 100 to 599");
  }
  const contentType = data.h["content-type"];
  return {
    contentType: typeof contentType === "string" ? contentType : null,
    upstreamStatus: typeof upstream === "string" ? upstream : null,
    body: b64urlDecode(data.b, "plaintext b"),
  };
}

function aeadSeal(key: Uint8Array, nonce: Uint8Array, aad: Uint8Array, plaintext: Uint8Array): Uint8Array {
  return chacha20poly1305(key, nonce, aad).encrypt(plaintext);
}

function aeadOpen(key: Uint8Array, nonce: Uint8Array, aad: Uint8Array, ciphertext: Uint8Array): Uint8Array {
  try {
    return chacha20poly1305(key, nonce, aad).decrypt(ciphertext);
  } catch {
    throw new PrivateEnvelopeError("envelope failed AEAD verification");
  }
}

function freshSecret(given: Uint8Array | undefined, label: string): Uint8Array {
  if (given === undefined) return x25519.utils.randomSecretKey();
  if (!isBytes(given, KEY_BYTES)) throw new PrivateEnvelopeError(`${label} must be 32 bytes`);
  return given;
}

function freshNonce(given: Uint8Array | undefined): Uint8Array {
  if (given === undefined) return randomBytes(NONCE_BYTES);
  if (!isBytes(given, NONCE_BYTES)) throw new PrivateEnvelopeError("nonce must be 12 bytes");
  return given;
}

function pubkeyBytes(value: Uint8Array | string): Uint8Array {
  const raw = typeof value === "string" ? hexToBytesStrict(value, "seller pubkey") : value;
  if (!isBytes(raw, KEY_BYTES)) throw new PrivateEnvelopeError("seller pubkey must be 32 bytes");
  return raw;
}

export interface SealRequestInput {
  /** Seller X25519 public key: 32 bytes or 64 lowercase hex. */
  sellerPubkey: Uint8Array | string;
  kid: string;
  method: string;
  /** Raw path+query as sent. A trailing bare `?` is dropped for the AAD. */
  target: string;
  body: Uint8Array;
  contentType: string | null;
  /** Deterministic test vectors only. Omit in real use, so a fresh key is drawn per message. */
  ephemeralSecretKey?: Uint8Array;
  /** Deterministic test vectors only. Omit in real use, so a fresh random nonce is drawn per message. */
  nonce?: Uint8Array;
}

/** Buyer state that opens the response to one request envelope. It holds the ephemeral secret: keep it in memory only. */
export interface SealedRequest {
  envelopeBytes: Uint8Array;
  /** Lowercase hex SHA-256 of envelopeBytes, bound into the response AAD. */
  envelopeSha256: string;
  method: string;
  /** Normalized AAD target. */
  target: string;
  kid: string;
  readonly sellerPubkey: Uint8Array;
  readonly epk: Uint8Array;
  readonly ephemeralSecretKey: Uint8Array;
}

/** Buyer: encrypt a request body to the seller with a fresh ephemeral key and nonce. */
export function sealRequest(input: SealRequestInput): SealedRequest {
  const sellerPub = pubkeyBytes(input.sellerPubkey);
  if (private402Kid(sellerPub) !== checkKid(input.kid)) {
    throw new PrivateEnvelopeError("kid is not the first 16 hex of SHA-256(seller pubkey)");
  }
  const esk = freshSecret(input.ephemeralSecretKey, "ephemeral secret key");
  const epk = x25519.getPublicKey(esk);
  const key = requestKey(x25519Shared(esk, sellerPub), epk, sellerPub);
  const n = freshNonce(input.nonce);
  const aad = requestAad(input.method, input.target, input.kid);
  const pt = encodePlaintext({ contentType: input.contentType, upstreamStatus: null, body: input.body }, "req");
  const envelopeBytes = encodeEnvelope({ v: 1, kid: input.kid, epk, n, ct: aeadSeal(key, n, aad, pt) });
  return {
    envelopeBytes,
    envelopeSha256: bytesToHex(sha256(envelopeBytes)),
    method: upperMethod(input.method),
    target: aadTarget(input.target),
    kid: input.kid,
    sellerPubkey: sellerPub,
    epk,
    ephemeralSecretKey: esk,
  };
}

/** Buyer: decrypt and verify a response envelope against the request envelope it answers and the HTTP status. */
export function openResponse(request: SealedRequest, status: number, envelopeBytes: Uint8Array): PrivatePlaintext {
  const envelope = parseEnvelope(envelopeBytes);
  if (envelope.kid !== request.kid) throw new PrivateEnvelopeError("response kid does not echo the request kid");
  const dhEe = x25519Shared(request.ephemeralSecretKey, envelope.epk);
  const dhSe = x25519Shared(request.ephemeralSecretKey, request.sellerPubkey);
  const key = responseKey(dhEe, dhSe, envelope.epk, request.epk, request.sellerPubkey);
  const aad = responseAad(request.method, request.target, request.kid, status, request.envelopeSha256);
  const plain = parsePlaintext(aeadOpen(key, envelope.n, aad, envelope.ct), "resp");
  checkUpstreamStatus(plain, status);
  return plain;
}

/**
 * upstream-status is valid only on outer HTTP 200. For "402" the body may be non-empty (the handler's
 * response); for any other value b must be empty. Any other combination is a bad h.
 */
function checkUpstreamStatus(plain: PrivatePlaintext, status: number): void {
  if (plain.upstreamStatus === null) return;
  if (status !== 200) throw new PrivateEnvelopeError("upstream-status is valid only on an outer HTTP 200");
  if (plain.upstreamStatus !== "402" && plain.body.length > 0) {
    throw new PrivateEnvelopeError("upstream-status other than 402 requires an empty b");
  }
}

/** Seller: an opened request plus what the seller needs to encrypt its response. */
export interface OpenedRequest {
  plaintext: PrivatePlaintext;
  method: string;
  target: string;
  kid: string;
  epk: Uint8Array;
  envelopeSha256: string;
}

export interface OpenRequestInput {
  sellerSecretKey: Uint8Array;
  method: string;
  /** The AAD target. A seller takes it only from X-KasGate-Request-Target. */
  target: string;
  envelopeBytes: Uint8Array;
}

/** Seller: decrypt a request envelope. Rejects unknown envelope fields, a kid mismatch, AEAD failure and a bad h. */
export function openRequest(input: OpenRequestInput): OpenedRequest {
  const sellerPub = x25519PublicKey(input.sellerSecretKey);
  const kid = private402Kid(sellerPub);
  const envelope = parseEnvelope(input.envelopeBytes);
  if (envelope.kid !== kid) throw new PrivateEnvelopeError("envelope kid does not match the seller key");
  const key = requestKey(x25519Shared(input.sellerSecretKey, envelope.epk), envelope.epk, sellerPub);
  const aad = requestAad(input.method, input.target, kid);
  const plaintext = parsePlaintext(aeadOpen(key, envelope.n, aad, envelope.ct), "req");
  return {
    plaintext,
    method: upperMethod(input.method),
    target: aadTarget(input.target),
    kid,
    epk: envelope.epk,
    envelopeSha256: bytesToHex(sha256(input.envelopeBytes)),
  };
}

export interface SealResponseInput {
  sellerSecretKey: Uint8Array;
  method: string;
  target: string;
  kid: string;
  /** The buyer's request epk. */
  epk: Uint8Array;
  /** Lowercase hex SHA-256 of the exact request envelope bytes. */
  requestEnvelopeSha256: string;
  /** The HTTP status the response is sent with. */
  status: number;
  plaintext: PrivatePlaintext;
  /** Deterministic test vectors only. */
  ephemeralSecretKey?: Uint8Array;
  /** Deterministic test vectors only. */
  nonce?: Uint8Array;
}

/** Seller: encrypt a response (HPKE Auth-style) with a fresh ephemeral key (rsk, rpk) and nonce. */
export function sealResponse(input: SealResponseInput): Uint8Array {
  const sellerPub = x25519PublicKey(input.sellerSecretKey);
  const rsk = freshSecret(input.ephemeralSecretKey, "response ephemeral secret key");
  const rpk = x25519.getPublicKey(rsk);
  const dhEe = x25519Shared(rsk, input.epk);
  const dhSe = x25519Shared(input.sellerSecretKey, input.epk);
  const key = responseKey(dhEe, dhSe, rpk, input.epk, sellerPub);
  const n = freshNonce(input.nonce);
  const aad = responseAad(input.method, input.target, input.kid, input.status, input.requestEnvelopeSha256);
  const pt = encodePlaintext(input.plaintext, "resp");
  return encodeEnvelope({ v: 1, kid: input.kid, epk: rpk, n, ct: aeadSeal(key, n, aad, pt) });
}

/** Generate a seller keypair on the seller's own machine. The secret key never goes to the gateway. */
export function generatePrivate402Keypair(): { secretKey: Uint8Array; key: Private402Key } {
  const secretKey = x25519.utils.randomSecretKey();
  const pub = x25519.getPublicKey(secretKey);
  return { secretKey, key: { v: 1, pubkey: bytesToHex(pub), kid: private402Kid(pub) } };
}
