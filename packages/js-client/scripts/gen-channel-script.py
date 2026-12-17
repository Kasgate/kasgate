#!/usr/bin/env python3
"""Regenerate src/channel-script.ts from channel-template.json and channel-template-v1-150bps.json.

channel-template.json is the language-neutral bytecode skeleton of the locked channel.sil (1.0 % close fee,
source_sha256 239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338). channel-template-v1-150bps.json is the
skeleton of the earlier 1.5 % covenant (source_sha256 16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221),
kept so channels opened on it can still be rendered (refund, close). Do not edit the PARTS arrays by hand.

Re-deriving the JSON from silverc (only needed if channel.sil itself changes):
  1. Build silverc from silverscript-lang 1.0.2 at git commit 7eb0463:
       cargo build --release -p silverscript-lang --bin silverc
  2. Confirm sha256(apps/gateway/app/channels/channel.sil) still equals the pin above.
  3. Compile the source with sentinel constructor arguments whose canonical push
     encodings are unique byte strings. Locate every occurrence of those encodings,
     split the bytecode into constant segments and argument slots, and prove the
     template against silverc on many argument variants (every script-num size
     class, all 256 network bytes at the template layer, treasury lengths, and a
     large random corpus). Then re-run this script and the JS / gateway fixture tests.
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src" / "channel-script.ts"
TEMPLATE = HERE / "channel-template.json"
LEGACY_TEMPLATE = HERE / "channel-template-v1-150bps.json"
SOURCE_SHA256 = "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338"
LEGACY_SOURCE_SHA256 = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"


def _parts(path: Path, expected_sha: str) -> str:
    t = json.loads(path.read_text())
    if t["source_sha256"] != expected_sha:
        raise SystemExit(f"unexpected source_sha256 in {path}: {t['source_sha256']}")
    return ",\n".join(
        f'  {{ const: "{p["const"]}" }}' if "const" in p else f'  {{ arg: "{p["arg"]}" }}' for p in t["parts"]
    )


def main() -> None:
    SRC.write_text(
        _TS.format(
            parts=_parts(TEMPLATE, SOURCE_SHA256),
            legacy_parts=_parts(LEGACY_TEMPLATE, LEGACY_SOURCE_SHA256),
            source_sha256=SOURCE_SHA256,
            legacy_source_sha256=LEGACY_SOURCE_SHA256,
        )
    )
    print(f"wrote {SRC}")


_TS = '''/** Channel redeem-script renderer for the locked kasgate-channels-v1 `channel.sil` (testnet-10; mainnet behind an explicit opt-in).
 *
 * PARTS is generated from `scripts/channel-template.json` (the 1.0 % close-fee covenant new channels open on) and
 * LEGACY_PARTS_150BPS from `scripts/channel-template-v1-150bps.json` (the earlier 1.5 % covenant, kept so channels
 * opened on it can still be refunded or closed) by `scripts/gen-channel-script.py`. Do not edit them by hand.
 * Each compiled script is a fixed 334-byte skeleton with the six constructor arguments spliced in as pushes;
 * JS does not need a SilverScript compiler. Byte-identical to `silverc` (silverscript-lang 1.0.2 @7eb0463) and to
 * kaspa 2.1.0's bundled SilverScript for source_sha256 {source_sha256} (current) and
 * {legacy_source_sha256} (legacy 1.5 %).
 *
 * Network byte 0x02 (testnet-10, `kaspatest:` P2SH) is the default; 0x01 (mainnet, `kaspa:`) is refused unless the
 * caller passes `{{ allowMainnet: true }}` (fails closed with `ConfigurationError` otherwise).
 * The JS caller must still supply the gateway-pinned `treasury_spk`, `timeoutDaa` (864000) and `maxMinerFee` (2_000_000)
 * from `ChannelParams`; only `buyer` and `seller` vary per channel.
 */
import {{ blake2b }} from "@noble/hashes/blake2.js";
import {{ bytesToHex }} from "@noble/hashes/utils.js";
import {{
  CHANNEL_NETWORK_BYTE_MAINNET,
  CHANNEL_NETWORK_BYTE_TESTNET,
  CHANNEL_LEGACY_SOURCE_SHA256_150BPS,
  CHANNEL_SOURCE_SHA256,
  ADDRESS_PREFIX_TESTNET,
  MAX_SCRIPT_INT,
}} from "./constants.js";
import {{ ConfigurationError }} from "./errors.js";
import {{ ADDRESS_VERSION_SCRIPT_HASH, addressFromPayload }} from "./keys.js";

if (CHANNEL_SOURCE_SHA256 !== "{source_sha256}") {{
  throw new ConfigurationError("CHANNEL_SOURCE_SHA256 does not match the channel-script template pin");
}}
if (CHANNEL_LEGACY_SOURCE_SHA256_150BPS !== "{legacy_source_sha256}") {{
  throw new ConfigurationError("CHANNEL_LEGACY_SOURCE_SHA256_150BPS does not match the legacy channel-script template pin");
}}

export interface ChannelRedeemArgs {{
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
}}

type Part =
  | {{ readonly const: string }}
  | {{ readonly arg: "buyer" | "seller" | "treasury_spk" | "network" | "timeout_daa" | "max_miner_fee" }};

/** Generated skeleton: constant hex segments alternating with constructor-arg slots. */
const PARTS: readonly Part[] = [
{parts},
];

/** Generated skeleton of the earlier 1.5 % covenant (no new channel opens on it; existing ones still render). */
const LEGACY_PARTS_150BPS: readonly Part[] = [
{legacy_parts},
];

function hexToBytes(hex: string): Uint8Array {{
  if (hex.length % 2 !== 0) throw new ConfigurationError("odd-length hex in channel-script template");
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) {{
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }}
  return out;
}}

function constBytes(parts: readonly Part[]): readonly (Uint8Array | undefined)[] {{
  return parts.map((p) => ("const" in p ? hexToBytes(p.const) : undefined));
}}

const TEMPLATES: ReadonlyMap<string, {{ parts: readonly Part[]; constants: readonly (Uint8Array | undefined)[] }}> = new Map([
  [CHANNEL_SOURCE_SHA256, {{ parts: PARTS, constants: constBytes(PARTS) }}],
  [CHANNEL_LEGACY_SOURCE_SHA256_150BPS, {{ parts: LEGACY_PARTS_150BPS, constants: constBytes(LEGACY_PARTS_150BPS) }}],
]);

/** Data push as silverc emits byte args: empty -> OP_0, else len-prefixed (0x4c/0x4d/0x4e for long data). No OP_N shortcut. */
export function pushData(data: Uint8Array): Uint8Array {{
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
}}

/** Minimal script-number push: 0 -> OP_0, -1 -> OP_1NEGATE, 1..16 -> OP_N, else len || sign-magnitude little-endian. */
export function pushInt(value: bigint): Uint8Array {{
  if (value === 0n) return Uint8Array.of(0x00);
  if (value === -1n) return Uint8Array.of(0x4f);
  if (value >= 1n && value <= 16n) return Uint8Array.of(0x50 + Number(value));
  const negative = value < 0n;
  let magnitude = negative ? -value : value;
  const bytes: number[] = [];
  while (magnitude > 0n) {{
    bytes.push(Number(magnitude & 0xffn));
    magnitude >>= 8n;
  }}
  const last = bytes.length - 1;
  const lastByte = bytes[last];
  if (lastByte === undefined) {{
    throw new RangeError("internal: empty script-num");
  }}
  if (lastByte & 0x80) bytes.push(negative ? 0x80 : 0x00);
  else if (negative) bytes[last] = lastByte | 0x80;
  return pushData(Uint8Array.from(bytes));
}}

function requireBytes(name: string, value: unknown, length: number): Uint8Array {{
  if (!(value instanceof Uint8Array) || value.length !== length) {{
    throw new ConfigurationError(`${{name}} must be a Uint8Array of ${{length}} bytes`);
  }}
  return value;
}}

function requireTreasurySpk(value: unknown): Uint8Array {{
  if (!(value instanceof Uint8Array)) {{
    throw new ConfigurationError("treasurySpk must be a Uint8Array");
  }}
  return value;
}}

function requireTimeoutDaa(value: unknown): bigint {{
  if (typeof value !== "bigint" || value < 0n || value >= 2n ** 32n) {{
    throw new ConfigurationError("timeoutDaa must be a bigint in the range 0 <= v < 2**32");
  }}
  return value;
}}

function requireMaxMinerFee(value: unknown): bigint {{
  if (typeof value !== "bigint" || value < -MAX_SCRIPT_INT || value > MAX_SCRIPT_INT) {{
    throw new ConfigurationError("maxMinerFee must be a bigint satisfying |v| <= 2**63-1");
  }}
  return value;
}}

export interface RenderChannelRedeemOptions {{
  /** Opt in to the mainnet network byte 0x01. Default false: mainnet is refused. */
  allowMainnet?: boolean;
  /**
   * Covenant source to render: `CHANNEL_SOURCE_SHA256` (default, 1.0 % close fee; every new channel) or
   * `CHANNEL_LEGACY_SOURCE_SHA256_150BPS` (a channel opened earlier on the 1.5 % covenant). Anything else throws.
   */
  sourceSha256?: string;
}}

/** Render the channel redeem script. Throws if the arguments are illegal, or mainnet without `allowMainnet`. */
export function renderChannelRedeem(args: ChannelRedeemArgs, options: RenderChannelRedeemOptions = {{}}): Uint8Array {{
  const buyer = requireBytes("buyer", args.buyer, 32);
  const seller = requireBytes("seller", args.seller, 32);
  const treasurySpk = requireTreasurySpk(args.treasurySpk);
  if (args.network === CHANNEL_NETWORK_BYTE_MAINNET) {{
    if (options.allowMainnet !== true) {{
      throw new ConfigurationError(
        "mainnet channel scripts (network byte 0x01) require an explicit opt-in (allowMainnet: true)",
      );
    }}
  }} else if (!Number.isInteger(args.network) || args.network !== CHANNEL_NETWORK_BYTE_TESTNET) {{
    throw new ConfigurationError("channel network byte must be 0x02 (testnet-10) or 0x01 (mainnet, opt-in)");
  }}
  const template = TEMPLATES.get(options.sourceSha256 ?? CHANNEL_SOURCE_SHA256);
  if (template === undefined) {{
    throw new ConfigurationError("unknown channel covenant source_sha256");
  }}
  const timeoutDaa = requireTimeoutDaa(args.timeoutDaa);
  const maxMinerFee = requireMaxMinerFee(args.maxMinerFee);
  const encoded = {{
    buyer: pushData(buyer),
    seller: pushData(seller),
    treasury_spk: pushData(treasurySpk),
    network: pushData(Uint8Array.of(args.network)),
    timeout_daa: pushInt(timeoutDaa),
    max_miner_fee: pushInt(maxMinerFee),
  }};
  const chunks = template.parts.map((part, i) => {{
    const constant = template.constants[i];
    if (constant !== undefined) return constant;
    if (!("arg" in part)) {{
      throw new ConfigurationError("internal: channel-script template part is missing an arg");
    }}
    return encoded[part.arg];
  }});
  const total = chunks.reduce((n, c) => n + c.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {{
    out.set(chunk, offset);
    offset += chunk.length;
  }}
  return out;
}}

/** P2SH script public key as hex: u16 BE version 0 || OP_BLAKE2B 0xaa, OP_DATA_32, blake2b-256(redeem), OP_EQUAL 0x87. */
export function p2shScriptPublicKeyHex(redeem: Uint8Array): string {{
  return `0000aa20${{bytesToHex(blake2b(redeem, {{ dkLen: 32 }}))}}87`;
}}

/** Kaspa P2SH address (version 8) of a redeem script: `kaspatest:p…` by default, `kaspa:p…` with `prefix = "kaspa:"`. */
export function p2shAddress(redeem: Uint8Array, prefix = `${{ADDRESS_PREFIX_TESTNET}}:`): string {{
  return addressFromPayload(prefix, ADDRESS_VERSION_SCRIPT_HASH, blake2b(redeem, {{ dkLen: 32 }}));
}}
'''


if __name__ == "__main__":
    main()
