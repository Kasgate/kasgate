/** Kaspa P2PK Schnorr key management, CashAddr encoding, and message signing. */

import { randomBytes } from "node:crypto";
import { schnorr } from "@noble/curves/secp256k1.js";
import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { NETWORK_CONFIG, type NetworkName } from "./types.js";

const CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
const ADDRESS_VERSION_PUBKEY = 0;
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
