"""Shared TN10 invariants, strict input validation, fee math, pinning and P2SH helpers for KasGate covenants v2.

Everything here is testnet-10 only (KCOS-17). Mainnet values are reserved for mainnet launch and
intentionally absent: any network other than `kaspa:testnet-10` (network byte 0x02) fails closed with
`CovenantError("wrong_network")`.

The helpers only ever see public keys, digests, signatures and amounts. They hold no keys and never build, sign or
submit a transaction.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import kaspa.experimental.silverscript as silverscript
from kaspa import Address, ScriptBuilder, address_from_script_public_key, pay_to_address_script

from app.bip340 import verify_schnorr

if TYPE_CHECKING:
    from kaspa import Binary

COMPILER_VERSION: Final = "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)"
NETWORK_ID: Final = "kaspa:testnet-10"
ADDRESS_PREFIX: Final = "kaspatest"
NETWORK_BYTE: Final = b"\x02"
MIN_OUT: Final = 20_000_000
"""Every covenant output must carry at least 0.2 KAS (20,000,000 sompi); also the treasury fee floor."""
FEE_PER_MILLE: Final = 15
"""Treasury fee numerator over 1000: fee = max(ceil(amount * 15 / 1000), MIN_OUT) (1.5%, as in channel.sil)."""
FEE_DENOMINATOR: Final = 1000
FEE_BPS: Final = 150
"""The same fee rate in basis points (15 / 1000 == 150 / 10_000)."""
MAX_SCRIPT_INT: Final = 2**63 - 1
"""Script integers are encoded with OpNum2Bin as signed 8-byte numbers, so amounts must stay below 2**63."""
MAX_FEE_BASE_SOMPI: Final = (MAX_SCRIPT_INT - 999) // 15
"""614_891_469_123_651_653: largest amount for which the script's `amount * 15 + 999` cannot overflow int64."""
ZERO_COVENANT_ID: Final = bytes(32)
MAX_MINER_FEE_SOMPI: Final = 2_000_000
"""TN10 default miner-fee allowance subtracted from refunds / change (same as channel.sil)."""

_SECP_P: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_NETWORK_ALIASES: Final = frozenset({"kaspa:testnet-10", "testnet-10"})


class CovenantError(ValueError):
    """An input or proof was rejected; `code` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def require_tn10(network: object) -> bytes:
    """Return `NETWORK_BYTE` for a testnet-10 network spec; fail closed on anything else (incl. mainnet / bool)."""
    if isinstance(network, bool):
        raise CovenantError("wrong_network", "network must not be a bool")
    if isinstance(network, int) and network == NETWORK_BYTE[0]:
        return NETWORK_BYTE
    if isinstance(network, bytes | bytearray) and bytes(network) == NETWORK_BYTE:
        return NETWORK_BYTE
    if isinstance(network, str) and network in _NETWORK_ALIASES:
        return NETWORK_BYTE
    raise CovenantError("wrong_network", "covenants v2 are testnet-10 only (network byte 0x02)")


def require_int(name: str, value: object, *, minimum: int = 0, maximum: int = MAX_SCRIPT_INT) -> int:
    """Strict int in [minimum, maximum]; `bool` and non-int types are rejected."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise CovenantError("bad_type", f"{name} must be an int")
    if not minimum <= value <= maximum:
        raise CovenantError("out_of_range", f"{name} outside {minimum}..{maximum}")
    return value


def require_bytes(name: str, value: object, length: int) -> bytes:
    """Exact-length bytes; a lowercase/uppercase hex `str` of the right length is also accepted."""
    if isinstance(value, str):
        if len(value) != 2 * length:
            raise CovenantError("bad_length", f"{name} must be {length} bytes")
        try:
            value = bytes.fromhex(value)
        except ValueError as exc:
            raise CovenantError("bad_hex", f"{name} is not valid hex") from exc
    if not isinstance(value, bytes | bytearray):
        raise CovenantError("bad_type", f"{name} must be bytes or hex")
    if len(value) != length:
        raise CovenantError("bad_length", f"{name} must be {length} bytes")
    return bytes(value)


def require_xonly_pubkey(name: str, value: object) -> bytes:
    """32-byte BIP-340 x-only public key that lifts to a secp256k1 point."""
    key = require_bytes(name, value, 32)
    x = int.from_bytes(key, "big")
    if x >= _SECP_P:
        raise CovenantError("bad_pubkey", f"{name} is not a valid x-only public key")
    y_sq = (pow(x, 3, _SECP_P) + 7) % _SECP_P
    y = pow(y_sq, (_SECP_P + 1) // 4, _SECP_P)
    if pow(y, 2, _SECP_P) != y_sq:
        raise CovenantError("bad_pubkey", f"{name} is not a valid x-only public key")
    return key


def require_covenant_id(value: object, name: str = "covenant_id") -> bytes:
    """32-byte covenant id that is not all-zero (a UTXO without a covenant binding must never be accepted)."""
    cov = require_bytes(name, value, 32)
    if cov == ZERO_COVENANT_ID:
        raise CovenantError("zero_covenant_id", f"{name} must not be all-zero (UTXO has no covenant binding)")
    return cov


def require_signature(name: str, value: object) -> bytes:
    return require_bytes(name, value, 64)


def covenant_fee(amount_sompi: int) -> int:
    """Treasury fee: max(ceil(amount * 15 / 1000), MIN_OUT), exact to the sompi (as every v2 contract computes it)."""
    amount = require_int("amount_sompi", amount_sompi, maximum=MAX_FEE_BASE_SOMPI)
    return max((amount * FEE_PER_MILLE + FEE_DENOMINATOR - 1) // FEE_DENOMINATOR, MIN_OUT)


@dataclass(frozen=True, slots=True)
class SettlementFigures:
    """Exact outputs a seller close / redemption must create (index 0 seller, 1 treasury, 2 optional change)."""

    amount_sompi: int
    fee_sompi: int
    seller_out_sompi: int
    treasury_out_sompi: int
    change_min_sompi: int | None
    """Minimum change output (remainder - max_miner_fee) or None when no change output is allowed."""


def settlement_figures(
    amount_sompi: int, value_sompi: int | None = None, max_miner_fee: int = MAX_MINER_FEE_SOMPI
) -> SettlementFigures:
    """Fee / MIN_OUT math for `amount_sompi` settled out of a covenant UTXO worth `value_sompi`."""
    amount = require_int("amount_sompi", amount_sompi, minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    fee_cap = require_int("max_miner_fee", max_miner_fee, maximum=MIN_OUT)
    fee = covenant_fee(amount)
    if amount - fee < MIN_OUT:
        raise CovenantError("below_min_out", "seller output after the treasury fee is below MIN_OUT (0.2 KAS)")
    change: int | None = None
    if value_sompi is not None:
        value = require_int("value_sompi", value_sompi, minimum=1)
        if amount > value:
            raise CovenantError("over_capacity", "amount exceeds the covenant UTXO value")
        remainder = value - amount
        if remainder - fee_cap >= MIN_OUT:
            change = remainder - fee_cap
    return SettlementFigures(amount, fee, amount - fee, fee, change)


def tagged_digest(tag_hash: bytes, *parts: bytes) -> bytes:
    """SHA256(TH || TH || parts...) with `TH = SHA256(tag)` (BIP-340 tagged-hash construction)."""
    return hashlib.sha256(tag_hash + tag_hash + b"".join(parts)).digest()


def u64le(name: str, value: int) -> bytes:
    """Little-endian 8-byte encoding; equals the script's `int as byte[8]` for 0 <= value < 2**63."""
    return require_int(name, value).to_bytes(8, "little")


def schnorr_ok(digest: bytes, pubkey: bytes, signature: bytes) -> bool:
    return verify_schnorr(digest, pubkey, signature)


# ---------------------------------------------------------------- pinning / compilation


def load_pinned_source(path: Path, expected_sha256: str) -> str:
    """Read a `.sil` file and refuse to continue unless its SHA-256 matches the pin."""
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise RuntimeError(f"{path.name} sha256 {digest} does not match the pinned {expected_sha256}")
    return raw.decode("utf-8")


def compile_bytecode(source: str, constructor: Sequence[object]) -> bytes:
    return bytes(silverscript.compile(source, list(constructor)).bytecode)


def check_dispatch_tags(
    name: str, source: str, dummy_constructor: Sequence[object], expected: Mapping[str, bytes]
) -> None:
    """Compile with dummy args and refuse to continue unless the entrypoint dispatch tags equal the pins."""
    compiled = silverscript.compile(source, list(dummy_constructor))
    tags = {str(entry.name): bytes(entry.dispatch_tag) for entry in compiled.abi}
    if tags != dict(expected):
        raise RuntimeError(f"{name} dispatch tags differ from the pinned tags")


DUMMY_SPK: Final = b"\x00\x00\x20" + bytes(32) + b"\xac"


# ---------------------------------------------------------------- addresses / scripts


def as_binary(data: bytes) -> "Binary":
    """The SDK accepts `bytes` wherever its stubs say `Binary` (hex str, bytes or list[int])."""
    return cast("Binary", data)


def p2pk_script_public_key(pubkey: bytes) -> bytes:
    """Serialized P2PK Schnorr SPK: version u16 (0) || 0x20 || x-only pubkey || OP_CHECKSIG (= `ScriptPubKeyP2PK`)."""
    return b"\x00\x00\x20" + require_xonly_pubkey("pubkey", pubkey) + b"\xac"


def tn10_script_public_key(address: str) -> bytes:
    """Serialized SPK (u16 big-endian version || script) of a valid `kaspatest:` address."""
    if not isinstance(address, str) or not address.startswith(f"{ADDRESS_PREFIX}:") or not Address.validate(address):
        raise CovenantError("bad_address", "address must be a valid kaspatest: address")
    spk = pay_to_address_script(Address(address))
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def tn10_p2pk_script_public_key(address: str) -> bytes:
    """SPK of a `kaspatest:` P2PK Schnorr address (the only payout kind the v2 contracts accept)."""
    spk = tn10_script_public_key(address)
    if len(spk) != 36 or spk[:3] != b"\x00\x00\x20" or spk[-1:] != b"\xac":
        raise CovenantError("bad_address", "address must be a kaspatest: P2PK Schnorr address")
    return spk


def p2sh_script_public_key(redeem: bytes) -> bytes:
    spk = ScriptBuilder.from_script(as_binary(redeem)).create_pay_to_script_hash_script()
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def p2sh_address(redeem: bytes) -> str:
    spk = ScriptBuilder.from_script(as_binary(redeem)).create_pay_to_script_hash_script()
    return str(address_from_script_public_key(spk, "testnet").to_string())
