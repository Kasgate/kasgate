/**
 * Kaspa P2PK keys and personal-message signatures.
 *
 * Uses @noble/curves (secp256k1 Schnorr) and @noble/hashes (keyed BLAKE2b), the same
 * construction as apps/web/lib/trial/kaspa-payer.ts and kaspa.sign_message.
 * The secret key is held only in this object and is never logged or serialised.
 */
import { schnorr } from "@noble/curves/secp256k1.js";
import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { ADDRESS_PREFIX_MAINNET, ADDRESS_PREFIX_TESTNET, PRIVATE_KEY_RE } from "./constants.js";
import { ConfigurationError } from "./errors.js";

const CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
const PERSONAL_MESSAGE_KEY = utf8ToBytes("PersonalMessageSigningHash");
export const ADDRESS_VERSION_PUBKEY = 0;
/** Compressed ECDSA public-key address version; 33-byte payload. */
export const ADDRESS_VERSION_PUBKEY_ECDSA = 1;
/** Script-hash (P2SH) address version; `kaspatest:p…` (or `kaspa:p…`) for a channel redeem script. */
export const ADDRESS_VERSION_SCRIPT_HASH = 8;

const ADDRESS_PAYLOAD_LENGTH: { readonly [version: number]: number } = {
  [ADDRESS_VERSION_PUBKEY]: 32,
  [ADDRESS_VERSION_PUBKEY_ECDSA]: 33,
  [ADDRESS_VERSION_SCRIPT_HASH]: 32,
};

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

const KNOWN_PREFIXES: ReadonlySet<string> = new Set([ADDRESS_PREFIX_TESTNET, ADDRESS_PREFIX_MAINNET]);

function requireKnownPrefix(prefix: string): string {
  if (!/^[a-z]+:$/.test(prefix)) {
    throw new ConfigurationError("address prefix must look like 'kaspatest:' or 'kaspa:'");
  }
  if (!KNOWN_PREFIXES.has(prefix.slice(0, -1))) {
    throw new ConfigurationError("only kaspatest: (testnet-10) and kaspa: (mainnet) addresses are supported");
  }
  return prefix;
}

/** Encode a Kaspa address from a version byte and payload: `kaspatest:` (testnet-10) or `kaspa:` (mainnet).
 * Which network is acceptable is enforced by the callers (402 challenge validation, the channel network gate).
 * Known versions: 0 Schnorr pubkey / 32 bytes, 1 ECDSA / 33 bytes, 8 P2SH / 32 bytes.
 */
export function addressFromPayload(prefix: string, version: number, payload: Uint8Array): string {
  const prefixColon = requireKnownPrefix(prefix);
  if (!Number.isInteger(version) || version < 0 || version > 255) {
    throw new ConfigurationError("address version must be a byte");
  }
  const expectedLength = ADDRESS_PAYLOAD_LENGTH[version];
  if (expectedLength === undefined) {
    throw new ConfigurationError("unsupported address version");
  }
  if (!(payload instanceof Uint8Array) || payload.length !== expectedLength) {
    throw new ConfigurationError(
      `address payload must be a Uint8Array of ${expectedLength} bytes for version ${version}`,
    );
  }
  const groups = toFiveBitGroups(Uint8Array.of(version, ...payload));
  const prefixValues = [...prefixColon.slice(0, -1)].map((ch) => ch.charCodeAt(0) & 31);
  let checksum = polymod([...prefixValues, 0, ...groups, 0, 0, 0, 0, 0, 0, 0, 0]);
  const checksumChars: string[] = [];
  for (let i = 0; i < 8; i += 1) {
    checksumChars.unshift(CHARSET.charAt(Number(checksum & 31n)) ?? "");
    checksum >>= 5n;
  }
  return `${prefixColon}${groups.map((v) => CHARSET.charAt(v)).join("")}${checksumChars.join("")}`;
}

/** P2PK Schnorr address (`kaspatest:q...` or `kaspa:q...`) of an x-only public key. */
export function p2pkAddress(prefix: string, xOnlyPublicKey: Uint8Array): string {
  if (xOnlyPublicKey.length !== 32) {
    throw new ConfigurationError("x-only public key must be 32 bytes");
  }
  return addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY, xOnlyPublicKey);
}

/** Decode a P2PK address to its x-only public key. */
export function decodeP2pkAddress(address: string): { prefix: string; publicKey: Uint8Array } {
  const colon = address.indexOf(":");
  if (colon <= 0) throw new ConfigurationError("invalid Kaspa address");
  const prefix = address.slice(0, colon);
  const data = address.slice(colon + 1);
  const values: number[] = [];
  for (const ch of data) {
    const idx = CHARSET.indexOf(ch);
    if (idx < 0) throw new ConfigurationError("invalid Kaspa address");
    values.push(idx);
  }
  if (values.length < 8) throw new ConfigurationError("invalid Kaspa address");
  const payload = values.slice(0, -8);
  const prefixValues = [...prefix].map((ch) => ch.charCodeAt(0) & 31);
  const checksum = polymod([...prefixValues, 0, ...values]);
  if (!KNOWN_PREFIXES.has(prefix)) {
    throw new ConfigurationError("only kaspatest: (testnet-10) and kaspa: (mainnet) addresses are supported");
  }
  if (checksum !== 0n) throw new ConfigurationError("invalid Kaspa address checksum");
  const bytes = fromFiveBitGroups(payload);
  if (bytes.length < 33 || bytes[0] !== ADDRESS_VERSION_PUBKEY) {
    throw new ConfigurationError("only P2PK (version 0) addresses are supported");
  }
  return { prefix, publicKey: bytes.slice(1, 33) };
}

/** P2PK script public key script: OP_DATA_32 <x-only-key> OP_CHECKSIG. */
export function p2pkScript(xOnlyPublicKey: Uint8Array): string {
  if (xOnlyPublicKey.length !== 32) {
    throw new ConfigurationError("x-only public key must be 32 bytes");
  }
  return `20${bytesToHex(xOnlyPublicKey)}ac`;
}

export function scriptForAddress(address: string): string {
  return p2pkScript(decodeP2pkAddress(address).publicKey);
}

/** Kaspa personal-message digest (kaspa.sign_message / verify_message): keyed BLAKE2b-256. */
export function personalMessageDigest(message: string): Uint8Array {
  return blake2b(utf8ToBytes(message), { dkLen: 32, key: PERSONAL_MESSAGE_KEY });
}

export class BuyerKey {
  readonly #secret: Uint8Array;
  readonly #publicKey: Uint8Array;
  readonly address: string;

  private constructor(secret: Uint8Array, addressPrefix: string) {
    this.#secret = secret;
    this.#publicKey = schnorr.getPublicKey(secret);
    this.address = p2pkAddress(addressPrefix, this.#publicKey);
  }

  static fromHex(privateKeyHex: string, addressPrefix = `${ADDRESS_PREFIX_TESTNET}:`): BuyerKey {
    if (typeof privateKeyHex !== "string") {
      throw new ConfigurationError("private_key_hex must be a 64-character hex string");
    }
    const match = PRIVATE_KEY_RE.exec(privateKeyHex.trim());
    if (match === null || match[1] === undefined) {
      throw new ConfigurationError("private_key_hex must be a 64-character hex string");
    }
    let secret: Uint8Array;
    try {
      secret = hexToBytes(match[1].toLowerCase());
    } catch (err) {
      throw new ConfigurationError("private_key_hex is not a valid secp256k1 secret key", { cause: err });
    }
    try {
      schnorr.getPublicKey(secret);
    } catch (err) {
      throw new ConfigurationError("private_key_hex is not a valid secp256k1 secret key", { cause: err });
    }
    return new BuyerKey(secret, addressPrefix);
  }

  /** 128-hex BIP-340 signature of the Kaspa personal-message digest, as kaspa.sign_message returns. */
  signMessage(message: string): string {
    return bytesToHex(schnorr.sign(personalMessageDigest(message), this.#secret));
  }

  /** The 64-hex secret, only for handing to the Kaspa WASM signer (`PrivateKey`); never log or serialise it. */
  exportSecretHex(): string {
    return bytesToHex(this.#secret);
  }

  get publicKeyHex(): string {
    return bytesToHex(this.#publicKey);
  }

  /** Script public key of this payer. */
  get script(): string {
    return p2pkScript(this.#publicKey);
  }

  toString(): string {
    return `BuyerKey(address=${this.address})`;
  }

  toJSON(): string {
    return this.toString();
  }
}

export function verifyMessage(message: string, signatureHex: string, xOnlyPublicKeyHex: string): boolean {
  try {
    return schnorr.verify(hexToBytes(signatureHex), personalMessageDigest(message), hexToBytes(xOnlyPublicKeyHex));
  } catch {
    return false;
  }
}


/** A decoded Kaspa address: prefix (without the colon), version byte and payload. */
export interface DecodedKaspaAddress {
  prefix: string;
  version: number;
  payload: Uint8Array;
}

/**
 * Strictly decode any supported Kaspa address (`kaspatest:` / `kaspa:`; version 0 Schnorr P2PK, 1 ECDSA P2PK,
 * 8 P2SH): lowercase only, no whitespace, known prefix, bech32 charset, valid checksum, exact payload length.
 */
export function decodeKaspaAddress(address: string): DecodedKaspaAddress {
  if (typeof address !== "string" || address.length === 0) throw new ConfigurationError("invalid Kaspa address");
  if (address !== address.toLowerCase()) throw new ConfigurationError("Kaspa addresses must be lowercase");
  const colon = address.indexOf(":");
  if (colon <= 0) throw new ConfigurationError("invalid Kaspa address");
  const prefix = address.slice(0, colon);
  if (!KNOWN_PREFIXES.has(prefix)) {
    throw new ConfigurationError("only kaspatest: (testnet-10) and kaspa: (mainnet) addresses are supported");
  }
  const values: number[] = [];
  for (const ch of address.slice(colon + 1)) {
    const idx = CHARSET.indexOf(ch);
    if (idx < 0) throw new ConfigurationError("invalid Kaspa address");
    values.push(idx);
  }
  if (values.length <= 8) throw new ConfigurationError("invalid Kaspa address");
  const prefixValues = [...prefix].map((ch) => ch.charCodeAt(0) & 31);
  if (polymod([...prefixValues, 0, ...values]) !== 0n) throw new ConfigurationError("invalid Kaspa address checksum");
  const groups = values.slice(0, -8);
  const bytes = fromFiveBitGroups(groups);
  const version = bytes[0];
  if (version === undefined) throw new ConfigurationError("invalid Kaspa address");
  const expected = ADDRESS_PAYLOAD_LENGTH[version];
  if (expected === undefined) throw new ConfigurationError("unsupported Kaspa address version");
  const payload = bytes.slice(1);
  if (payload.length !== expected) throw new ConfigurationError("invalid Kaspa address payload length");
  // Canonical encoding only: re-encoding must give back the exact same string (no padding tricks).
  if (addressFromPayload(`${prefix}:`, version, payload) !== address) {
    throw new ConfigurationError("non-canonical Kaspa address");
  }
  return { prefix, version, payload };
}

/** Script public key script (no version) paying a decoded address: P2PK Schnorr, P2PK ECDSA or P2SH. */
export function scriptForKaspaAddress(address: string): string {
  const { version, payload } = decodeKaspaAddress(address);
  const hex = bytesToHex(payload);
  if (version === ADDRESS_VERSION_PUBKEY) return `20${hex}ac`;
  if (version === ADDRESS_VERSION_PUBKEY_ECDSA) return `21${hex}ab`;
  return `aa20${hex}87`;
}
