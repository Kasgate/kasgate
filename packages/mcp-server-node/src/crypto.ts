/** Kaspa P2PK Schnorr key management, CashAddr encoding/decoding, and signing. */

import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { schnorr } from "@noble/curves/secp256k1.js";
import { blake2b } from "@noble/hashes/blake2.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { NETWORK_CONFIG, type NetworkName } from "./types.js";

const CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
const ADDRESS_VERSION_PUBKEY = 0;
const ADDRESS_VERSION_PUBKEY_ECDSA = 1;
const ADDRESS_VERSION_SCRIPT_HASH = 8;
const PERSONAL_MESSAGE_KEY = utf8ToBytes("PersonalMessageSigningHash");
const PRIVATE_KEY_RE = /^(?:0x)?([0-9a-fA-F]{64})$/;

const GENERATORS: readonly bigint[] = [
  0x98f2bc8e61n,
  0x79b76d99e2n,
  0xf33e5fb3c4n,
  0xae2eabe2a8n,
  0x1e4f43e470n,
];

function polymod(values: readonly number[]): bigint {
  let c = 1n;
  for (const d of values) {
    const c0 = Number(c >> 35n);
    c = ((c & 0x07ffffffffn) << 5n) ^ BigInt(d);
    GENERATORS.forEach((g, bit) => {
      if ((c0 >> bit) & 1) c ^= g;
    });
  }
  return c ^ 1n;
}

function toFiveBitGroups(bytes: Uint8Array): number[] {
  const out: number[] = [];
  let buffer = 0;
  let bits = 0;
  for (const byte of bytes) {
    buffer = (buffer << 8) | byte;
    bits += 8;
    while (bits >= 5) {
      out.push((buffer >> (bits - 5)) & 31);
      bits -= 5;
    }
    buffer &= (1 << bits) - 1;
  }
  if (bits > 0) out.push((buffer << (5 - bits)) & 31);
  return out;
}

function fromFiveBitGroups(groups: readonly number[]): Uint8Array {
  const out: number[] = [];
  let buffer = 0;
  let bits = 0;
  for (const value of groups) {
    buffer = (buffer << 5) | value;
    bits += 5;
    if (bits >= 8) {
      out.push((buffer >> (bits - 8)) & 255);
      bits -= 8;
    }
  }
  return Uint8Array.from(out);
}

/** Encode a 32-byte x-only public key as a Kaspa P2PK address (kaspa:q... or kaspatest:q...). */
export function encodeP2pkAddress(prefix: string, xOnlyPublicKey: Uint8Array): string {
  if (prefix !== "kaspa:" && prefix !== "kaspatest:") {
    throw new Error(`Unsupported Kaspa address prefix: ${prefix}`);
  }
  if (xOnlyPublicKey.length !== 32) {
    throw new Error("x-only public key must be 32 bytes");
  }
  const groups = toFiveBitGroups(Uint8Array.of(ADDRESS_VERSION_PUBKEY, ...xOnlyPublicKey));
  const prefixName = prefix.slice(0, -1);
  const prefixValues = [...prefixName].map((ch) => ch.charCodeAt(0) & 31);
  let checksum = polymod([...prefixValues, 0, ...groups, 0, 0, 0, 0, 0, 0, 0, 0]);
  const checksumChars: string[] = [];
  for (let i = 0; i < 8; i += 1) {
    checksumChars.unshift(CHARSET.charAt(Number(checksum & 31n)));
    checksum >>= 5n;
  }
  return `${prefix}${groups.map((v) => CHARSET.charAt(v)).join("")}${checksumChars.join("")}`;
}

/** Decode a Kaspa address to its scriptPublicKey hex (version 0). */
export function scriptPublicKeyForAddress(address: string): { prefix: string; version: number; scriptHex: string } {
  const normalized = address.trim().toLowerCase();
  const colon = normalized.indexOf(":");
  if (colon <= 0) {
    throw new Error(`Invalid Kaspa address: ${address}`);
  }
  const prefix = normalized.slice(0, colon);
  if (prefix !== "kaspa" && prefix !== "kaspatest") {
    throw new Error(`Unsupported Kaspa address prefix: ${prefix}`);
  }
  const data = normalized.slice(colon + 1);
  const values: number[] = [];
  for (const ch of data) {
    const idx = CHARSET.indexOf(ch);
    if (idx < 0) throw new Error(`Invalid character in Kaspa address: ${address}`);
    values.push(idx);
  }
  if (values.length < 8) throw new Error(`Invalid Kaspa address length: ${address}`);
  const prefixValues = [...prefix].map((ch) => ch.charCodeAt(0) & 31);
  if (polymod([...prefixValues, 0, ...values]) !== 0n) {
    throw new Error(`Invalid Kaspa address checksum: ${address}`);
  }
  const bytes = fromFiveBitGroups(values.slice(0, -8));
  if (bytes.length < 33) {
    throw new Error(`Invalid Kaspa address payload: ${address}`);
  }
  const addrVersion = bytes[0];
  if (addrVersion === ADDRESS_VERSION_PUBKEY) {
    return { prefix, version: 0, scriptHex: `20${bytesToHex(bytes.slice(1, 33))}ac` };
  }
  if (addrVersion === ADDRESS_VERSION_PUBKEY_ECDSA && bytes.length >= 34) {
    return { prefix, version: 0, scriptHex: `21${bytesToHex(bytes.slice(1, 34))}ab` };
  }
  if (addrVersion === ADDRESS_VERSION_SCRIPT_HASH) {
    return { prefix, version: 0, scriptHex: `aa20${bytesToHex(bytes.slice(1, 33))}87` };
  }
  throw new Error(`Unsupported Kaspa address version: ${String(addrVersion)}`);
}

/** Generate a cryptographically secure 32-byte secp256k1 private key as 64 lowercase hex chars. */
export function generatePrivateKeyHex(): string {
  for (let attempt = 0; attempt < 8; attempt += 1) {
    const candidate = randomBytes(32);
    try {
      schnorr.getPublicKey(candidate);
      return bytesToHex(candidate);
    } catch {
      // Retry if scalar is out of secp256k1 curve order range
    }
  }
  throw new Error("Failed to generate a valid secp256k1 private key");
}

/** Kaspa personal-message digest using keyed BLAKE2b-256. */
export function personalMessageDigest(message: string): Uint8Array {
  return blake2b(utf8ToBytes(message), { dkLen: 32, key: PERSONAL_MESSAGE_KEY });
}

/**
 * Isolated agent signing key. The secret key is stored in a private class field and is never
 * exposed via JSON serialization or util.inspect.
 */
export class KaspaAgentKey {
  readonly #secret: Uint8Array;
  readonly #secretHex: string;
  readonly #publicKey: Uint8Array;
  readonly publicKeyHex: string;
  readonly address: string;
  readonly network: NetworkName;

  private constructor(secretHex: string, network: NetworkName) {
    const match = PRIVATE_KEY_RE.exec(secretHex.trim());
    if (match === null || match[1] === undefined) {
      throw new Error("Private key must be a 64-character hex string");
    }
    const cleanHex = match[1].toLowerCase();
    const secretBytes = hexToBytes(cleanHex);
    const pubKey = schnorr.getPublicKey(secretBytes);
    this.#secret = secretBytes;
    this.#secretHex = cleanHex;
    this.#publicKey = pubKey;
    this.publicKeyHex = bytesToHex(pubKey);
    this.network = network;
    this.address = encodeP2pkAddress(NETWORK_CONFIG[network].addressPrefix, pubKey);
  }

  static fromHex(privateKeyHex: string, network: NetworkName): KaspaAgentKey {
    return new KaspaAgentKey(privateKeyHex, network);
  }

  /** Sign a 32-byte transaction sighash digest using BIP-340 Schnorr. */
  signDigest(digest32: Uint8Array): string {
    if (digest32.length !== 32) {
      throw new Error("Sighash digest must be 32 bytes");
    }
    return bytesToHex(schnorr.sign(digest32, this.#secret));
  }

  /** Sign a Kaspa personal message and return a 128-char lowercase hex BIP-340 Schnorr signature. */
  signMessage(message: string): string {
    const digest = personalMessageDigest(message);
    return bytesToHex(schnorr.sign(digest, this.#secret));
  }

  /** Verify a personal message signature against this key's public key. */
  verifyMessage(message: string, signatureHex: string): boolean {
    const digest = personalMessageDigest(message);
    return schnorr.verify(hexToBytes(signatureHex), digest, this.#publicKey);
  }

  /** Sign a KasGate payer proof (kasgate:v1:<nonce>:<txId>). */
  signPayerProof(nonce: string, txId: string): string {
    return this.signMessage(`kasgate:v1:${nonce}:${txId}`);
  }

  /** Internal secret list for output redaction filters only. */
  redactionTokens(): readonly string[] {
    return [this.#secretHex];
  }

  toJSON(): Record<string, string> {
    return {
      address: this.address,
      network: this.network,
      publicKeyHex: this.publicKeyHex,
    };
  }

  [Symbol.for("nodejs.util.inspect.custom")](): string {
    return `KaspaAgentKey(address=${this.address}, network=${this.network})`;
  }
}


const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX128_RE = /^[0-9a-f]{128}$/;

/** RFC 8785 (JCS) canonical JSON serialization with deterministic UTF-16 key ordering. */
export function canonicalJson(value: unknown): string {
  if (value === null || typeof value === "boolean" || typeof value === "string") {
    return JSON.stringify(value);
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new Error("Canonical JSON does not allow non-finite numbers");
    }
    return JSON.stringify(Object.is(value, -0) ? 0 : value);
  }
  if (typeof value === "bigint") {
    return value.toString();
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalJson(item)).join(",")}]`;
  }
  if (typeof value === "object") {
    const rec = value as Record<string, unknown>;
    const keys = Object.keys(rec)
      .filter((k) => rec[k] !== undefined)
      .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    const pairs = keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(rec[k])}`);
    return `{${pairs.join(",")}}`;
  }
  throw new Error(`Unsupported value type in canonical JSON: ${typeof value}`);
}

/** Standard BIP-340 tagged hash: SHA256(SHA256(tag) || SHA256(tag) || message). */
export function bip340TaggedHash(tag: string, message: Uint8Array): Uint8Array {
  const tagHash = sha256(utf8ToBytes(tag));
  const combined = new Uint8Array(tagHash.length * 2 + message.length);
  combined.set(tagHash, 0);
  combined.set(tagHash, tagHash.length);
  combined.set(message, tagHash.length * 2);
  return sha256(combined);
}

/** Verify a 64-byte lowercase hex BIP-340 Schnorr signature against a 32-byte x-only pubkey and 32-byte digest. */
export function verifyBip340Schnorr(
  digest32: Uint8Array,
  publicKeyHex: string,
  signatureHex: string,
): boolean {
  if (digest32.length !== 32) return false;
  if (!HEX64_RE.test(publicKeyHex) || !HEX128_RE.test(signatureHex)) return false;
  try {
    return schnorr.verify(hexToBytes(signatureHex), digest32, hexToBytes(publicKeyHex));
  } catch {
    return false;
  }
}

/** Compute lowercase hex SHA-256 of UTF-8 text or raw bytes. */
export function sha256Hex(data: string | Uint8Array): string {
  const hash = createHash("sha256");
  if (typeof data === "string") {
    hash.update(data, "utf8");
  } else {
    hash.update(data);
  }
  return hash.digest("hex");
}

/** Constant-time comparison of two lowercase hex strings of equal length. */
export function timingSafeHexEqual(a: string, b: string): boolean {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const bufA = Buffer.from(a.toLowerCase(), "utf8");
  const bufB = Buffer.from(b.toLowerCase(), "utf8");
  if (bufA.length !== bufB.length) return false;
  return timingSafeEqual(bufA, bufB);
}
