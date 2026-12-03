/** Channel params and `ChannelOpenIn` for kasgate-channels-v1 (testnet-10 only): strict parsing and the pin checks.
 *
 * Mirrors `packages/buyer-sdk/kasgate_client/channel_protocol.py` (`ChannelParams`, `verify_params`,
 * `ChannelOpenRequest`, `resolve_network`). Nothing is committed (no sompi leaves the wallet) until every pin below
 * holds: `source_sha256`, `compiler_version`, `voucher_tag`, `network`, `timeout_daa`, `max_miner_fee_sompi` and a
 * `kaspatest:` P2PK `treasury_address`.
 */

import { secp256k1 } from "@noble/curves/secp256k1.js";
import { bytesToHex, hexToBytes } from "@noble/hashes/utils.js";
import type { ChannelParams } from "./channel.js";
import {
  CHANNEL_COMPILER_VERSION,
  CHANNEL_MAX_MINER_FEE_SOMPI,
  CHANNEL_SOURCE_SHA256,
  CHANNEL_TIMEOUT_DAA,
  CHANNEL_VOUCHER_TAG,
  MAX_SCRIPT_INT,
  NETWORK_ID_TESTNET,
} from "./constants.js";
import { ChannelNetworkError, ChannelProtocolError } from "./errors.js";
import { decodeP2pkAddress } from "./keys.js";

const HEX32_RE = /^[0-9a-f]{64}$/;
const MAINNET_NAMES: ReadonlySet<string> = new Set(["mainnet", "kaspa:mainnet"]);
const TESTNET_NAMES: ReadonlySet<string> = new Set(["testnet-10", "kaspa:testnet-10"]);

/** Request body of `POST /v1/channels` (gateway `ChannelOpenIn`, extra=forbid). */
export interface ChannelOpenIn {
  slug: string;
  funding_txid: string;
  output_index: number;
  buyer_pubkey: string;
  capacity_sompi: bigint;
}

export interface VerifiedChannelParams {
  params: ChannelParams;
  /** Serialized treasury script public key: u16 BE version || script (36 bytes for a P2PK treasury). */
  treasurySpk: Uint8Array;
  merchantPubkey: Uint8Array;
}

export interface VerifyChannelParamsOptions {
  /** When set, `treasury_address` must equal it exactly (the buyer's own pin of the gateway treasury). */
  expectedTreasuryAddress?: string;
}

/** Mainnet is refused, and channels-v1 only exists on testnet-10; returns the canonical network name. */
export function resolveChannelNetwork(network: string): typeof NETWORK_ID_TESTNET {
  if (MAINNET_NAMES.has(network)) {
    throw new ChannelNetworkError(
      "mainnet is refused: kasgate-channels-v1 exists on testnet-10 only (there is no mainnet contract)",
    );
  }
  if (!TESTNET_NAMES.has(network)) {
    throw new ChannelNetworkError(`unsupported network ${JSON.stringify(network)}; channels-v1 supports testnet-10`);
  }
  return NETWORK_ID_TESTNET;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function requireString(body: Record<string, unknown>, key: string): string {
  const value = body[key];
  if (typeof value !== "string") throw new ChannelProtocolError(`malformed channel params: ${key} must be a string`);
  return value;
}

function requireHex32(body: Record<string, unknown>, key: string): string {
  const value = requireString(body, key);
  if (!HEX32_RE.test(value)) throw new ChannelProtocolError(`malformed channel params: ${key} must be 32-byte lowercase hex`);
  return value;
}

/** A JSON integer 1..2**53-1 as bigint. Larger values (or fractions, exponents, strings) are refused, never rounded. */
function requirePositiveInteger(body: Record<string, unknown>, key: string): bigint {
  const value = body[key];
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 1) {
    throw new ChannelProtocolError(`malformed channel params: ${key} must be a positive safe integer`);
  }
  return BigInt(value);
}

/** Parse the `GET /v1/channels/params` body. Unknown fields are ignored; every listed field is required and typed. */
export function parseChannelParams(text: string): ChannelParams {
  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch (cause) {
    throw new ChannelProtocolError("malformed channel params from the gateway: not JSON", { cause });
  }
  if (!isRecord(body)) throw new ChannelProtocolError("malformed channel params from the gateway: not an object");
  const network = requireString(body, "network");
  if (network !== NETWORK_ID_TESTNET) {
    if (MAINNET_NAMES.has(network) || network.includes("mainnet")) {
      throw new ChannelNetworkError("the gateway offered a mainnet channel; channels-v1 exists on testnet-10 only");
    }
    throw new ChannelNetworkError(`the gateway offered network ${JSON.stringify(network)}; channels-v1 is testnet-10 only`);
  }
  return {
    network: NETWORK_ID_TESTNET,
    merchant_pubkey: requireHex32(body, "merchant_pubkey"),
    treasury_address: requireString(body, "treasury_address"),
    timeout_daa: requirePositiveInteger(body, "timeout_daa"),
    min_capacity_sompi: requirePositiveInteger(body, "min_capacity_sompi"),
    max_miner_fee_sompi: requirePositiveInteger(body, "max_miner_fee_sompi"),
    price_sompi: requirePositiveInteger(body, "price_sompi"),
    source_sha256: requireHex32(body, "source_sha256"),
    compiler_version: requireString(body, "compiler_version"),
    voucher_tag: requireString(body, "voucher_tag"),
  };
}

function isOnCurve(xOnly: Uint8Array): boolean {
  try {
    secp256k1.Point.fromBytes(Uint8Array.of(2, ...xOnly));
    return true;
  } catch {
    return false;
  }
}

/** Refuse anything that differs from the pinned contract before a single sompi is committed. */
export function verifyChannelParams(params: ChannelParams, options: VerifyChannelParamsOptions = {}): VerifiedChannelParams {
  if (params.network !== NETWORK_ID_TESTNET) {
    throw new ChannelNetworkError("channel params are not for testnet-10");
  }
  if (params.source_sha256 !== CHANNEL_SOURCE_SHA256) {
    throw new ChannelProtocolError("gateway source_sha256 differs from the pinned channel.sil");
  }
  if (params.compiler_version !== CHANNEL_COMPILER_VERSION) {
    throw new ChannelProtocolError("gateway compiler_version differs from the pinned compiler");
  }
  if (params.voucher_tag !== CHANNEL_VOUCHER_TAG) {
    throw new ChannelProtocolError("gateway voucher_tag differs from the contract");
  }
  if (params.timeout_daa !== CHANNEL_TIMEOUT_DAA) {
    throw new ChannelProtocolError(
      `gateway timeout_daa ${params.timeout_daa} differs from the contract ${CHANNEL_TIMEOUT_DAA}`,
    );
  }
  if (params.max_miner_fee_sompi !== CHANNEL_MAX_MINER_FEE_SOMPI) {
    throw new ChannelProtocolError("gateway max_miner_fee_sompi differs from the contract");
  }
  if (params.price_sompi < 1n || params.price_sompi > MAX_SCRIPT_INT) {
    throw new ChannelProtocolError("gateway price_sompi is out of range");
  }
  if (!params.treasury_address.startsWith("kaspatest:")) {
    if (params.treasury_address.startsWith("kaspa:")) {
      throw new ChannelNetworkError("treasury_address is a mainnet address; channels-v1 is testnet-10 only");
    }
    throw new ChannelProtocolError("treasury_address is not a kaspatest: address");
  }
  if (options.expectedTreasuryAddress !== undefined && params.treasury_address !== options.expectedTreasuryAddress) {
    throw new ChannelProtocolError("gateway treasury_address differs from the treasury this buyer pinned");
  }
  let treasuryKey: Uint8Array;
  try {
    treasuryKey = decodeP2pkAddress(params.treasury_address).publicKey;
  } catch (cause) {
    throw new ChannelProtocolError("gateway treasury_address is not a valid kaspatest: P2PK address", { cause });
  }
  const merchantPubkey = hexToBytes(params.merchant_pubkey);
  if (!isOnCurve(merchantPubkey)) {
    throw new ChannelProtocolError("gateway merchant_pubkey is not a valid x-only secp256k1 key");
  }
  const treasurySpk = new Uint8Array(treasuryKey.length + 4);
  treasurySpk.set([0x00, 0x00, 0x20], 0);
  treasurySpk.set(treasuryKey, 3);
  treasurySpk[treasurySpk.length - 1] = 0xac;
  return { params, treasurySpk, merchantPubkey };
}

/** Strict `ChannelOpenIn`: exactly these five fields, validated. */
export function channelOpenIn(input: {
  slug: string;
  fundingTxid: string;
  outputIndex: number;
  buyerPubkey: string;
  capacitySompi: bigint;
}): ChannelOpenIn {
  const { slug, fundingTxid, outputIndex, buyerPubkey, capacitySompi } = input;
  if (typeof slug !== "string" || slug.length < 1 || slug.length > 64) {
    throw new ChannelProtocolError("ChannelOpenIn.slug must be 1..64 characters");
  }
  if (typeof fundingTxid !== "string" || !HEX32_RE.test(fundingTxid)) {
    throw new ChannelProtocolError("ChannelOpenIn.funding_txid must be 32-byte lowercase hex");
  }
  if (!Number.isInteger(outputIndex) || outputIndex < 0 || outputIndex > 2 ** 32 - 1) {
    throw new ChannelProtocolError("ChannelOpenIn.output_index must be 0..2**32-1");
  }
  if (typeof buyerPubkey !== "string" || !HEX32_RE.test(buyerPubkey)) {
    throw new ChannelProtocolError("ChannelOpenIn.buyer_pubkey must be 32-byte lowercase hex");
  }
  if (typeof capacitySompi !== "bigint" || capacitySompi < 1n || capacitySompi > MAX_SCRIPT_INT) {
    throw new ChannelProtocolError("ChannelOpenIn.capacity_sompi must be a bigint 1..2**63-1");
  }
  return Object.freeze({
    slug,
    funding_txid: fundingTxid,
    output_index: outputIndex,
    buyer_pubkey: buyerPubkey,
    capacity_sompi: capacitySompi,
  });
}

/** JSON text of a `ChannelOpenIn`; the capacity is written as an exact integer literal (never a rounded double). */
export function serializeChannelOpenIn(body: ChannelOpenIn): string {
  return (
    `{"slug":${JSON.stringify(body.slug)},"funding_txid":${JSON.stringify(body.funding_txid)},` +
    `"output_index":${body.output_index},"buyer_pubkey":${JSON.stringify(body.buyer_pubkey)},` +
    `"capacity_sompi":${body.capacity_sompi.toString()}}`
  );
}

/** `{channel_id}` of a 201 answer; unknown fields are ignored. */
export function parseChannelOpenResponse(text: string): string {
  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch (cause) {
    throw new ChannelProtocolError("malformed POST /v1/channels answer", { cause });
  }
  if (!isRecord(body) || typeof body.channel_id !== "string" || !HEX32_RE.test(body.channel_id)) {
    throw new ChannelProtocolError("malformed POST /v1/channels answer");
  }
  return body.channel_id;
}

export function hexOf(bytes: Uint8Array): string {
  return bytesToHex(bytes);
}
