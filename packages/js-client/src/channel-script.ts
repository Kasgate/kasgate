/** Channel redeem-script renderer for the locked kasgate-channels-v1 `channel.sil` (testnet-10; mainnet behind an explicit opt-in).
 *
 * PARTS is generated from `scripts/channel-template.json` (the 1.0 % close-fee covenant new channels open on) and
 * LEGACY_PARTS_150BPS from `scripts/channel-template-v1-150bps.json` (the earlier 1.5 % covenant, kept so channels
 * opened on it can still be refunded or closed) by `scripts/gen-channel-script.py`. Do not edit them by hand.
 * Each compiled script is a fixed 334-byte skeleton with the six constructor arguments spliced in as pushes;
 * JS does not need a SilverScript compiler. Byte-identical to `silverc` (silverscript-lang 1.0.2 @7eb0463) and to
 * kaspa 2.1.0's bundled SilverScript for source_sha256 239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338 (current) and
 * 16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221 (legacy 1.5 %).
 *
 * Network byte 0x02 (testnet-10, `kaspatest:` P2SH) is the default; 0x01 (mainnet, `kaspa:`) is refused unless the
 * caller passes `{ allowMainnet: true }` (fails closed with `ConfigurationError` otherwise).
 * The JS caller must still supply the gateway-pinned `treasury_spk`, `timeoutDaa` (864000) and `maxMinerFee` (2_000_000)
 * from `ChannelParams`; only `buyer` and `seller` vary per channel.
 */
import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import {
  CHANNEL_NETWORK_BYTE_MAINNET,
  CHANNEL_NETWORK_BYTE_TESTNET,
  CHANNEL_LEGACY_SOURCE_SHA256_150BPS,
  CHANNEL_SOURCE_SHA256,
  ADDRESS_PREFIX_TESTNET,
  MAX_SCRIPT_INT,
} from "./constants.js";
import { ConfigurationError } from "./errors.js";
import { ADDRESS_VERSION_SCRIPT_HASH, addressFromPayload } from "./keys.js";

if (CHANNEL_SOURCE_SHA256 !== "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338") {
  throw new ConfigurationError("CHANNEL_SOURCE_SHA256 does not match the channel-script template pin");
}
if (CHANNEL_LEGACY_SOURCE_SHA256_150BPS !== "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221") {
  throw new ConfigurationError("CHANNEL_LEGACY_SOURCE_SHA256_150BPS does not match the legacy channel-script template pin");
}

export interface ChannelRedeemArgs {
  /** 32-byte x-only buyer key. */
  buyer: Uint8Array;
  /** 32-byte x-only merchant (seller) key: the gateway snapshot `merchant_pubkey`. */
  seller: Uint8Array;
  /** Serialized treasury script public key: u16 big-endian version || script (36 bytes for a P2PK treasury). */
  treasurySpk: Uint8Array;
  /** Network byte: `CHANNEL_NETWORK_BYTE_TESTNET` (0x02), or `CHANNEL_NETWORK_BYTE_MAINNET` (0x01) with `allowMainnet`. */
  network: number;
  /** Relative refund timeout in DAA score units, 0 <= v < 2**32 (gateway pins 864000). */
  timeoutDaa: bigint;
  /** Contract `max_miner_fee`, |v| <= 2**63-1 (gateway pins 2_000_000). */
  maxMinerFee: bigint;
}

type Part =
  | { readonly const: string }
  | { readonly arg: "buyer" | "seller" | "treasury_spk" | "network" | "timeout_daa" | "max_miner_fee" };

/** Generated skeleton: constant hex segments alternating with constructor-arg slots. */
const PARTS: readonly Part[] = [
  { const: "7604ecabfcc887637553798201419d7552798201409d757882599f69757682599f6975b3519c695379" },
  { arg: "seller" },
  { const: "ac697800a2697600a06976084588888888888808a16920651caff06167ff8acd747fe8953918e85f4969e1679880667d0f4791998412afb9cf762000000000000000000000000000000000000000000000000000000000000000008791697852797e" },
  { arg: "network" },
  { const: "7e787e547958cd7e537958cd7e557978a8" },
  { arg: "buyer" },
  { const: "d769b9be547978a16954795a9502e7039302e8039604002d31017804002d3101a0637877685679789404002d3101a26903000020" },
  { arg: "seller" },
  { const: "7e01ac7e00c258795379949c6900c378876951c252799c6951c3" },
  { arg: "treasury_spk" },
  { const: "8769537958799476" },
  { arg: "max_miner_fee" },
  { const: "9404002d3101a26303000020" },
  { arg: "buyer" },
  { const: "7e01ac7eb4539c6952c25279" },
  { arg: "max_miner_fee" },
  { const: "94a26952c37887697567b4529c69687575757575757575757575755167760417a2027b876375768201419d75b3519c69" },
  { arg: "timeout_daa" },
  { const: "7600050000000001a569b176" },
  { arg: "buyer" },
  { const: "ac697551676a6868" },
];

/** Generated skeleton of the earlier 1.5 % covenant (no new channel opens on it; existing ones still render). */
const LEGACY_PARTS_150BPS: readonly Part[] = [
  { const: "7604ecabfcc887637553798201419d7552798201409d757882599f69757682599f6975b3519c695379" },
  { arg: "seller" },
  { const: "ac697800a2697600a06976084588888888888808a16920651caff06167ff8acd747fe8953918e85f4969e1679880667d0f4791998412afb9cf762000000000000000000000000000000000000000000000000000000000000000008791697852797e" },
  { arg: "network" },
  { const: "7e787e547958cd7e537958cd7e557978a8" },
  { arg: "buyer" },
  { const: "d769b9be547978a16954795f9502e7039302e8039604002d31017804002d3101a0637877685679789404002d3101a26903000020" },
  { arg: "seller" },
  { const: "7e01ac7e00c258795379949c6900c378876951c252799c6951c3" },
  { arg: "treasury_spk" },
  { const: "8769537958799476" },
  { arg: "max_miner_fee" },
  { const: "9404002d3101a26303000020" },
  { arg: "buyer" },
  { const: "7e01ac7eb4539c6952c25279" },
  { arg: "max_miner_fee" },
  { const: "94a26952c37887697567b4529c69687575757575757575757575755167760417a2027b876375768201419d75b3519c69" },
  { arg: "timeout_daa" },
  { const: "7600050000000001a569b176" },
  { arg: "buyer" },
  { const: "ac697551676a6868" },
];

function hexToBytes(hex: string): Uint8Array {
  if (hex.length % 2 !== 0) throw new ConfigurationError("odd-length hex in channel-script template");
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) {
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function constBytes(parts: readonly Part[]): readonly (Uint8Array | undefined)[] {
  return parts.map((p) => ("const" in p ? hexToBytes(p.const) : undefined));
}

const TEMPLATES: ReadonlyMap<string, { parts: readonly Part[]; constants: readonly (Uint8Array | undefined)[] }> = new Map([
  [CHANNEL_SOURCE_SHA256, { parts: PARTS, constants: constBytes(PARTS) }],
  [CHANNEL_LEGACY_SOURCE_SHA256_150BPS, { parts: LEGACY_PARTS_150BPS, constants: constBytes(LEGACY_PARTS_150BPS) }],
]);

/** Data push as silverc emits byte args: empty -> OP_0, else len-prefixed (0x4c/0x4d/0x4e for long data). No OP_N shortcut. */
export function pushData(data: Uint8Array): Uint8Array {
  const n = data.length;
  let head: number[];
  if (n === 0) return Uint8Array.of(0x00);
  if (n <= 75) head = [n];
  else if (n <= 0xff) head = [0x4c, n];
  else if (n <= 0xffff) head = [0x4d, n & 0xff, n >> 8];
  else head = [0x4e, n & 0xff, (n >> 8) & 0xff, (n >> 16) & 0xff, (n >>> 24) & 0xff];
  const out = new Uint8Array(head.length + n);
  out.set(head, 0);
  out.set(data, head.length);
  return out;
}

/** Minimal script-number push: 0 -> OP_0, -1 -> OP_1NEGATE, 1..16 -> OP_N, else len || sign-magnitude little-endian. */
export function pushInt(value: bigint): Uint8Array {
  if (value === 0n) return Uint8Array.of(0x00);
  if (value === -1n) return Uint8Array.of(0x4f);
  if (value >= 1n && value <= 16n) return Uint8Array.of(0x50 + Number(value));
  const negative = value < 0n;
  let magnitude = negative ? -value : value;
  const bytes: number[] = [];
  while (magnitude > 0n) {
    bytes.push(Number(magnitude & 0xffn));
    magnitude >>= 8n;
  }
  const last = bytes.length - 1;
  const lastByte = bytes[last];
  if (lastByte === undefined) {
    throw new RangeError("internal: empty script-num");
  }
  if (lastByte & 0x80) bytes.push(negative ? 0x80 : 0x00);
  else if (negative) bytes[last] = lastByte | 0x80;
  return pushData(Uint8Array.from(bytes));
}

function requireBytes(name: string, value: unknown, length: number): Uint8Array {
  if (!(value instanceof Uint8Array) || value.length !== length) {
    throw new ConfigurationError(`${name} must be a Uint8Array of ${length} bytes`);
  }
  return value;
}

function requireTreasurySpk(value: unknown): Uint8Array {
  if (!(value instanceof Uint8Array)) {
    throw new ConfigurationError("treasurySpk must be a Uint8Array");
  }
  return value;
}

function requireTimeoutDaa(value: unknown): bigint {
  if (typeof value !== "bigint" || value < 0n || value >= 2n ** 32n) {
    throw new ConfigurationError("timeoutDaa must be a bigint in the range 0 <= v < 2**32");
  }
  return value;
}

function requireMaxMinerFee(value: unknown): bigint {
  if (typeof value !== "bigint" || value < -MAX_SCRIPT_INT || value > MAX_SCRIPT_INT) {
    throw new ConfigurationError("maxMinerFee must be a bigint satisfying |v| <= 2**63-1");
  }
  return value;
}

export interface RenderChannelRedeemOptions {
  /** Opt in to the mainnet network byte 0x01. Default false: mainnet is refused. */
  allowMainnet?: boolean;
  /**
   * Covenant source to render: `CHANNEL_SOURCE_SHA256` (default, 1.0 % close fee; every new channel) or
   * `CHANNEL_LEGACY_SOURCE_SHA256_150BPS` (a channel opened earlier on the 1.5 % covenant). Anything else throws.
   */
  sourceSha256?: string;
}

/** Render the channel redeem script. Throws if the arguments are illegal, or mainnet without `allowMainnet`. */
export function renderChannelRedeem(args: ChannelRedeemArgs, options: RenderChannelRedeemOptions = {}): Uint8Array {
  const buyer = requireBytes("buyer", args.buyer, 32);
  const seller = requireBytes("seller", args.seller, 32);
  const treasurySpk = requireTreasurySpk(args.treasurySpk);
  if (args.network === CHANNEL_NETWORK_BYTE_MAINNET) {
    if (options.allowMainnet !== true) {
      throw new ConfigurationError(
        "mainnet channel scripts (network byte 0x01) require an explicit opt-in (allowMainnet: true)",
      );
    }
  } else if (!Number.isInteger(args.network) || args.network !== CHANNEL_NETWORK_BYTE_TESTNET) {
    throw new ConfigurationError("channel network byte must be 0x02 (testnet-10) or 0x01 (mainnet, opt-in)");
  }
  const template = TEMPLATES.get(options.sourceSha256 ?? CHANNEL_SOURCE_SHA256);
  if (template === undefined) {
    throw new ConfigurationError("unknown channel covenant source_sha256");
  }
  const timeoutDaa = requireTimeoutDaa(args.timeoutDaa);
  const maxMinerFee = requireMaxMinerFee(args.maxMinerFee);
  const encoded = {
    buyer: pushData(buyer),
    seller: pushData(seller),
    treasury_spk: pushData(treasurySpk),
    network: pushData(Uint8Array.of(args.network)),
    timeout_daa: pushInt(timeoutDaa),
    max_miner_fee: pushInt(maxMinerFee),
  };
  const chunks = template.parts.map((part, i) => {
    const constant = template.constants[i];
    if (constant !== undefined) return constant;
    if (!("arg" in part)) {
      throw new ConfigurationError("internal: channel-script template part is missing an arg");
    }
    return encoded[part.arg];
  });
  const total = chunks.reduce((n, c) => n + c.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

/** P2SH script public key as hex: u16 BE version 0 || OP_BLAKE2B 0xaa, OP_DATA_32, blake2b-256(redeem), OP_EQUAL 0x87. */
export function p2shScriptPublicKeyHex(redeem: Uint8Array): string {
  return `0000aa20${bytesToHex(blake2b(redeem, { dkLen: 32 }))}87`;
}

/** Kaspa P2SH address (version 8) of a redeem script: `kaspatest:p…` by default, `kaspa:p…` with `prefix = "kaspa:"`. */
export function p2shAddress(redeem: Uint8Array, prefix = `${ADDRESS_PREFIX_TESTNET}:`): string {
  return addressFromPayload(prefix, ADDRESS_VERSION_SCRIPT_HASH, blake2b(redeem, { dkLen: 32 }));
}
