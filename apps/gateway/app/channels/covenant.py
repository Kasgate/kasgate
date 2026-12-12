"""Pinned channel covenant: source hash, compiler, constants and the exact expected script public key.

The gateway compiles the same `channel.sil` the buyer SDK compiles, with the same constructor arguments, and requires
the funding output's script public key to match byte for byte. It never builds, signs or submits a transaction.

Wave 4A: the compile / address helpers take the 1-byte network (`NETWORK_BYTE` 0x02 testnet-10 by default,
`MAINNET_NETWORK_BYTE` 0x01 for offline mainnet vectors). Runtime use of mainnet is gated in `app.channels.params`.
The pinned `channel.sil` (and its 1.5% / 0.2 KAS fee constants) is the same on both networks.
"""

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import kaspa.experimental.silverscript as silverscript
from kaspa import Address, ScriptBuilder, address_from_script_public_key, pay_to_address_script

if TYPE_CHECKING:
    from kaspa import Binary

SOURCE_PATH: Final = Path(__file__).with_name("channel.sil")
SOURCE_SHA256: Final = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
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


def _load_source() -> str:
    raw = SOURCE_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != SOURCE_SHA256:
        raise RuntimeError(f"channel.sil sha256 {digest} does not match the pinned {SOURCE_SHA256}")
    return raw.decode("utf-8")


SOURCE: Final = _load_source()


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
    buyer_pubkey: bytes, merchant_pubkey: bytes, treasury_address: str, timeout_daa: int, network: int = NETWORK_BYTE
) -> bytes:
    """Channel redeem script for one (buyer, merchant) pair; argument order matches `channel.sil`."""
    constructor = [
        buyer_pubkey,
        merchant_pubkey,
        script_public_key_bytes(treasury_address),
        bytes([require_channel_network(network)]),
        timeout_daa,
        MAX_MINER_FEE_SOMPI,
    ]
    return bytes(silverscript.compile(SOURCE, constructor).bytecode)


def p2sh_script_public_key(redeem: bytes) -> bytes:
    spk = ScriptBuilder.from_script(as_binary(redeem)).create_pay_to_script_hash_script()
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def p2sh_address(redeem: bytes, network: int = NETWORK_BYTE) -> str:
    """P2SH address of `redeem`: `kaspatest:` for 0x02 (default), `kaspa:` for 0x01."""
    spk = ScriptBuilder.from_script(as_binary(redeem)).create_pay_to_script_hash_script()
    sdk_network = _SDK_NETWORK_BY_BYTE[require_channel_network(network)]
    return str(address_from_script_public_key(spk, sdk_network).to_string())


def _check_dispatch_tags() -> None:
    dummy_spk = b"\x00\x00\x20" + bytes(32) + b"\xac"
    compiled = silverscript.compile(SOURCE, [bytes(32), bytes(32), dummy_spk, bytes([NETWORK_BYTE]), 1, 1])
    tags = {str(entry.name): bytes(entry.dispatch_tag) for entry in compiled.abi}
    if tags != {"close": CLOSE_DISPATCH_TAG, "refund": REFUND_DISPATCH_TAG}:
        raise RuntimeError("channel.sil dispatch tags differ from the pinned close/refund tags")


_check_dispatch_tags()
