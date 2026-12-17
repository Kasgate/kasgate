"""Pinned channel covenant: source hash, compiler, constants and the exact expected script public key.

The gateway compiles the same `channel.sil` the buyer SDK compiles, with the same constructor arguments, and requires
the funding output's script public key to match byte for byte. It never builds, signs or submits a transaction.

Wave 4A: the compile / address helpers take the 1-byte network (`NETWORK_BYTE` 0x02 testnet-10 by default,
`MAINNET_NETWORK_BYTE` 0x01 for offline mainnet vectors). Runtime use of mainnet is gated in `app.channels.params`.
The pinned `channel.sil` (and its 1.0% / 0.2 KAS fee constants) is the same on both networks.

Close fee versions: new channels are opened on `channel.sil` (1.0 % = 100 bps, floor 0.2 KAS, the GateKeeper rate).
Channels opened earlier on `channel_v1_150bps.sil` (1.5 % = 150 bps, same floor, sha256 `LEGACY_SOURCE_SHA256`) stay
valid: both sources are pinned, `redeem_script` compiles either by `close_fee_bps`, and `detect_channel_close_fee_bps`
recognises which one a recorded channel uses from its script public key, so no stored column is needed.
"""

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import kaspa.experimental.silverscript as silverscript
from kaspa import Address, ScriptBuilder, address_from_script_public_key, pay_to_address_script

from app.channels.voucher import CLOSE_FEE_BPS, LEGACY_CLOSE_FEE_BPS, require_close_fee_bps

if TYPE_CHECKING:
    from kaspa import Binary

SOURCE_PATH: Final = Path(__file__).with_name("channel.sil")
SOURCE_SHA256: Final = "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338"
# The earlier 1.5 % covenant: no new channel is opened on it, but channels already funded on it close at 150 bps.
LEGACY_SOURCE_PATH: Final = Path(__file__).with_name("channel_v1_150bps.sil")
LEGACY_SOURCE_SHA256: Final = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
COMPILER_VERSION: Final = "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)"
NETWORK_ID: Final = "kaspa:testnet-10"
ADDRESS_PREFIX: Final = "kaspatest"
NETWORK_BYTE: Final = 0x02
MAINNET_NETWORK_ID: Final = "kaspa:mainnet"
MAINNET_ADDRESS_PREFIX: Final = "kaspa"
MAINNET_NETWORK_BYTE: Final = 0x01
ADDRESS_PREFIX_BY_NETWORK_BYTE: Final = {NETWORK_BYTE: ADDRESS_PREFIX, MAINNET_NETWORK_BYTE: MAINNET_ADDRESS_PREFIX}
NETWORK_BYTE_BY_ID: Final = {NETWORK_ID: NETWORK_BYTE, MAINNET_NETWORK_ID: MAINNET_NETWORK_BYTE}
_SDK_NETWORK_BY_BYTE: Final = {NETWORK_BYTE: "testnet", MAINNET_NETWORK_BYTE: "mainnet"}
TIMEOUT_DAA: Final = 864_000
SAFETY_MARGIN_DAA: Final = 36_000
MIN_CAPACITY_SOMPI: Final = 500_000_000
MAX_MINER_FEE_SOMPI: Final = 2_000_000
CLOSE_DISPATCH_TAG: Final = bytes.fromhex("ecabfcc8")
REFUND_DISPATCH_TAG: Final = bytes.fromhex("17a2027b")


def _load_source(path: Path | None = None, pinned: str | None = None) -> str:
    """The pinned source at `path` (default: the current `SOURCE_PATH` / `SOURCE_SHA256`, read at call time)."""
    path = SOURCE_PATH if path is None else path
    pinned = SOURCE_SHA256 if pinned is None else pinned
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != pinned:
        raise RuntimeError(f"{path.name} sha256 {digest} does not match the pinned {pinned}")
    return raw.decode("utf-8")


SOURCE: Final = _load_source()
LEGACY_SOURCE: Final = _load_source(LEGACY_SOURCE_PATH, LEGACY_SOURCE_SHA256)
SOURCE_BY_CLOSE_FEE_BPS: Final = {CLOSE_FEE_BPS: SOURCE, LEGACY_CLOSE_FEE_BPS: LEGACY_SOURCE}
SOURCE_SHA256_BY_CLOSE_FEE_BPS: Final = {CLOSE_FEE_BPS: SOURCE_SHA256, LEGACY_CLOSE_FEE_BPS: LEGACY_SOURCE_SHA256}
# Probe order for recorded channels: the current covenant first (the common case), then the legacy one.
_CLOSE_FEE_BPS_PROBE_ORDER: Final = (CLOSE_FEE_BPS, LEGACY_CLOSE_FEE_BPS)


def as_binary(data: bytes) -> "Binary":
    """The SDK accepts `bytes` wherever its stubs say `Binary` (hex str, bytes or list[int])."""
    return cast("Binary", data)


def require_channel_network(network: object) -> int:
    """The channel network byte: 0x02 (testnet-10) or 0x01 (mainnet); `ValueError` for anything else (incl. bool)."""
    if isinstance(network, bool) or not isinstance(network, int) or network not in _SDK_NETWORK_BY_BYTE:
        raise ValueError("channel network must be 0x02 (testnet-10) or 0x01 (mainnet)")
    return network


def script_public_key_bytes(address: str) -> bytes:
    """Serialized script public key (u16 big-endian version || script) of a Kaspa address."""
    spk = pay_to_address_script(Address(address))
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


@lru_cache(maxsize=1024)
def redeem_script(
    buyer_pubkey: bytes,
    merchant_pubkey: bytes,
    treasury_address: str,
    timeout_daa: int,
    network: int = NETWORK_BYTE,
    close_fee_bps: int = CLOSE_FEE_BPS,
) -> bytes:
    """Channel redeem script for one (buyer, merchant) pair; argument order matches `channel.sil`.

    `close_fee_bps` picks the covenant source: 100 (default, `channel.sil`) for every new channel, 150
    (`channel_v1_150bps.sil`) only to recompute the script of a channel opened on the earlier covenant."""
    source = SOURCE_BY_CLOSE_FEE_BPS[require_close_fee_bps(close_fee_bps)]
    constructor = [
        buyer_pubkey,
        merchant_pubkey,
        script_public_key_bytes(treasury_address),
        bytes([require_channel_network(network)]),
        timeout_daa,
        MAX_MINER_FEE_SOMPI,
    ]
    return bytes(silverscript.compile(source, constructor).bytecode)


def p2sh_script_public_key(redeem: bytes) -> bytes:
    spk = ScriptBuilder.from_script(as_binary(redeem)).create_pay_to_script_hash_script()
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def p2sh_address(redeem: bytes, network: int = NETWORK_BYTE) -> str:
    """P2SH address of `redeem`: `kaspatest:` for 0x02 (default), `kaspa:` for 0x01."""
    spk = ScriptBuilder.from_script(as_binary(redeem)).create_pay_to_script_hash_script()
    sdk_network = _SDK_NETWORK_BY_BYTE[require_channel_network(network)]
    return str(address_from_script_public_key(spk, sdk_network).to_string())


@lru_cache(maxsize=4096)
def detect_channel_close_fee_bps(
    script_public_key_hex: str,
    buyer_pubkey: bytes,
    merchant_pubkey: bytes,
    treasury_address: str,
    timeout_daa: int,
    network: int = NETWORK_BYTE,
) -> int | None:
    """Close fee rate (100 or 150 bps) of the covenant whose P2SH script public key equals `script_public_key_hex`.

    Recompiles the recorded channel's constructor arguments against each pinned source (current first) and compares
    byte for byte; `None` when neither matches (for example the treasury address changed since the channel opened)."""
    recorded = script_public_key_hex.lower()
    for bps in _CLOSE_FEE_BPS_PROBE_ORDER:
        try:
            redeem = redeem_script(buyer_pubkey, merchant_pubkey, treasury_address, timeout_daa, network, bps)
        except Exception:  # noqa: BLE001 - a malformed snapshot or address can match no covenant
            return None
        if p2sh_script_public_key(redeem).hex() == recorded:
            return bps
    return None


def _check_dispatch_tags() -> None:
    dummy_spk = b"\x00\x00\x20" + bytes(32) + b"\xac"
    for source in SOURCE_BY_CLOSE_FEE_BPS.values():
        compiled = silverscript.compile(source, [bytes(32), bytes(32), dummy_spk, bytes([NETWORK_BYTE]), 1, 1])
        tags = {str(entry.name): bytes(entry.dispatch_tag) for entry in compiled.abi}
        if tags != {"close": CLOSE_DISPATCH_TAG, "refund": REFUND_DISPATCH_TAG}:
            raise RuntimeError("channel.sil dispatch tags differ from the pinned close/refund tags")


_check_dispatch_tags()
