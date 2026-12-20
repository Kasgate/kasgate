"""Strict address validation for the stablecoin rails and the buyer-owned Kaspa refund address."""

import hashlib
import re
from typing import Final

from app.swap.types import (
    ACTIVE_RAILS,
    InvalidPayoutAddressError,
    InvalidRefundAddressError,
    StablecoinRail,
    UnsupportedRailError,
)

_EVM_RE: Final = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EVM_ZERO: Final = "0x" + "0" * 40
_BASE58_ALPHABET: Final = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX: Final = {char: index for index, char in enumerate(_BASE58_ALPHABET)}
TRON_ADDRESS_VERSION: Final = 0x41
# kaspa bech32-style payload charset (cashaddr alphabet).
_KASPA_CHARSET: Final = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_KASPA_PAYLOAD_LENGTHS: Final = frozenset({61, 63})  # P2PK Schnorr / P2SH (61), P2PK ECDSA (63)


#: Checkout-rail spellings of stablecoin rails (Pay checkout uses asset:chain, e.g. usdc:base / usdt:bnb / usdt:solana).
RAIL_ALIASES: Final[dict[str, str]] = {
    "usdt:trc20": StablecoinRail.TRON_USDT.value,
    "usdc:base": StablecoinRail.BASE_USDC.value,
    "usdt:base": StablecoinRail.BASE_USDT.value,
    "usdt:bnb": StablecoinRail.BNB_USDT.value,
    "usdt:solana": StablecoinRail.SOLANA_USDT.value,
}


def normalize_rail(value: str) -> str:
    """Trim, lower-case and map checkout aliases, so every spelling of a rail is judged the same way."""
    text = value.strip().lower()
    return RAIL_ALIASES.get(text, text)


def parse_rail(value: str) -> StablecoinRail:
    try:
        return StablecoinRail(normalize_rail(value))
    except ValueError:
        offered = ", ".join(r.value for r in ACTIVE_RAILS)
        raise UnsupportedRailError(f"{value!r} is not a supported stablecoin rail ({offered})") from None


def require_active_rail(rail: StablecoinRail) -> StablecoinRail:
    """The rail for a NEW quote or settlement; a known but retired rail (tron:usdt) is refused with 422."""
    if rail not in ACTIVE_RAILS:
        offered = ", ".join(r.value for r in ACTIVE_RAILS)
        raise UnsupportedRailError(f"{rail.value!r} is no longer offered; supported stablecoin rails: {offered}")
    return rail


def base58_encode(raw: bytes) -> str:
    """Encode bytes into canonical Base58 (preserving leading zero bytes as leading '1's)."""
    leading = len(raw) - len(raw.lstrip(b"\x00"))
    number = int.from_bytes(raw, "big")
    chars: list[str] = []
    while number:
        number, rem = divmod(number, 58)
        chars.append(_BASE58_ALPHABET[rem])
    return "1" * leading + "".join(reversed(chars))


def base58_decode(value: str) -> bytes:
    number = 0
    for char in value:
        digit = _BASE58_INDEX.get(char)
        if digit is None:
            raise ValueError(f"{char!r} is not a Base58 character")
        number = number * 58 + digit
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading = len(value) - len(value.lstrip("1"))
    return b"\x00" * leading + body


def base58check_decode(value: str) -> bytes:
    """Decode Base58Check and verify its 4-byte double-SHA256 checksum; returns version + payload."""
    raw = base58_decode(value)
    if len(raw) < 5:
        raise ValueError("too short for Base58Check")
    payload, checksum = raw[:-4], raw[-4:]
    if hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] != checksum:
        raise ValueError("bad Base58Check checksum")
    return payload


def validate_evm_address(address: str, *, rail: StablecoinRail = StablecoinRail.BASE_USDC) -> str:
    if not _EVM_RE.fullmatch(address):
        raise InvalidPayoutAddressError(f"a {rail.value} payout address must be 0x followed by 40 hex characters")
    if address.lower() == _EVM_ZERO:
        raise InvalidPayoutAddressError("the zero address can never receive a payout")
    return address


def validate_solana_address(address: str) -> str:
    if not (32 <= len(address) <= 44):
        raise InvalidPayoutAddressError("a solana:usdt payout address must be a 32-byte Base58 Solana public key")
    try:
        raw = base58_decode(address)
    except ValueError as exc:
        raise InvalidPayoutAddressError(f"invalid solana:usdt payout address: {exc}") from None
    if len(raw) != 32:
        raise InvalidPayoutAddressError("a solana:usdt payout address must decode to exactly 32 bytes")
    if raw == b"\x00" * 32:
        raise InvalidPayoutAddressError("the zero address can never receive a payout")
    return address


def validate_tron_address(address: str) -> str:
    if len(address) != 34 or not address.startswith("T"):
        raise InvalidPayoutAddressError("a tron:usdt payout address must be a 34-character Base58Check T... address")
    try:
        payload = base58check_decode(address)
    except ValueError as exc:
        raise InvalidPayoutAddressError(f"invalid tron:usdt payout address: {exc}") from None
    if len(payload) != 21 or payload[0] != TRON_ADDRESS_VERSION:
        raise InvalidPayoutAddressError("a tron:usdt payout address must carry version byte 0x41 and 20 bytes")
    return address


def validate_payout_address(rail: StablecoinRail, address: str) -> str:
    """The merchant's payout address for `rail` (strict per-rail format); raises InvalidPayoutAddressError."""
    candidate = address.strip()
    if candidate != address or not candidate:
        raise InvalidPayoutAddressError("the payout address must not be empty or carry surrounding whitespace")
    if rail in (StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT, StablecoinRail.BNB_USDT):
        return validate_evm_address(candidate, rail=rail)
    if rail is StablecoinRail.SOLANA_USDT:
        return validate_solana_address(candidate)
    return validate_tron_address(candidate)


def kaspa_address_shape_ok(address: str, prefix: str) -> bool:
    head, sep, payload = address.partition(":")
    return (
        sep == ":"
        and head == prefix
        and len(payload) in _KASPA_PAYLOAD_LENGTHS
        and all(char in _KASPA_CHARSET for char in payload)
    )


def validate_refund_address(
    address: str | None, *, prefix: str, treasury_address: str, deposit_address: str | None = None
) -> str:
    """The buyer-owned Kaspa refund address for a fixed-rate swap.

    Required; must be a valid Kaspa address on the active network (`prefix`, checksum verified) and must never be
    the KasGate treasury or the provider's swap deposit address (case-insensitive)."""
    if address is None or not address.strip():
        raise InvalidRefundAddressError("buyer_refund_address is required for a fixed-rate swap")
    candidate = address.strip().lower()
    if not kaspa_address_shape_ok(candidate, prefix):
        raise InvalidRefundAddressError(f"buyer_refund_address must be a valid '{prefix}:' Kaspa address")
    from kaspa import Address

    if not Address.validate(candidate):
        raise InvalidRefundAddressError("buyer_refund_address has a bad checksum")
    if candidate == treasury_address.strip().lower():
        raise InvalidRefundAddressError("buyer_refund_address must be buyer-owned, never the KasGate treasury")
    if deposit_address is not None and candidate == deposit_address.strip().lower():
        raise InvalidRefundAddressError("buyer_refund_address must be buyer-owned, never the swap deposit address")
    return candidate
