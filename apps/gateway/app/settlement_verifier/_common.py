"""Shared, pure helpers for the Wave 4B settlement verifier: errors, strict integer / hex parsing, and address
validation for the three chains the 3-hash settlement rail touches (Kaspa, Base/EVM, Tron).

All chain crypto is re-used from ``app.pay_addresses`` (Kaspa Bech32 polymod, EIP-55 Keccak-256, Tron Base58Check);
nothing here re-implements a checksum. Everything is fail closed: any malformed value raises
``SettlementVerificationError`` with a machine-readable ``code``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from app.pay_addresses import (
    _KASPA_CHARSET_INDEX,
    _KASPA_CHECKSUM_CHARS,
    _KASPA_PAYLOAD_BYTES,
    SettlementAddressError,
    _base58_decode,
    _check_text,
    _convert_5_to_8,
    _kaspa_polymod,
    _validate_evm,
    _validate_tron,
)

MAX_UINT64: Final = (1 << 64) - 1
MAX_UINT256: Final = (1 << 256) - 1
ERC20_TRANSFER_TOPIC0: Final = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TRANSFER_TOPIC0_HEX: Final = ERC20_TRANSFER_TOPIC0[2:]
ZERO_TOPIC_PAD: Final = "0" * 24  # the top 12 bytes of an ABI-encoded address topic

_HEX64_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX40_RE: Final = re.compile(r"^[0-9a-fA-F]{40}$")
_QUANTITY_RE: Final = re.compile(r"^0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})$")


class SettlementVerificationError(ValueError):
    """A settlement verification input, reply or result is not acceptable. ``code`` is machine readable."""

    code: str
    message: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------------------------- strict scalars


def strict_int(value: object, field: str, *, minimum: int = 0, maximum: int = MAX_UINT64) -> int:
    """``value`` as an ``int`` in ``[minimum, maximum]``; ``bool`` and every other type are refused."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettlementVerificationError(f"invalid_{field}", f"{field} must be an integer")
    if not minimum <= value <= maximum:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} must be in [{minimum}, {maximum}]")
    return value


def u64_from_reply(value: object, field: str) -> int:
    """A node / indexer u64: a non-negative ``int`` or a short base-10 digit string (Kaspa RPC and REST send both)."""
    if isinstance(value, bool):
        raise SettlementVerificationError("malformed_reply", f"{field} is malformed")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
        parsed = int(value)
    else:
        raise SettlementVerificationError("malformed_reply", f"{field} is malformed")
    if not 0 <= parsed <= MAX_UINT64:
        raise SettlementVerificationError("malformed_reply", f"{field} is out of range")
    return parsed


def hex_quantity(value: object, field: str) -> int:
    """An Ethereum JSON-RPC QUANTITY (``0x``-prefixed, no leading zeros, at most 256 bits)."""
    if not isinstance(value, str) or not _QUANTITY_RE.fullmatch(value):
        raise SettlementVerificationError("malformed_reply", f"{field} is not a valid hex quantity")
    return int(value, 16)


def word256(value: object, field: str, *, allow_0x: bool) -> str:
    """A 32-byte word as 64 lowercase hex characters (``0x`` optional only when ``allow_0x``)."""
    if not isinstance(value, str):
        raise SettlementVerificationError("malformed_reply", f"{field} is not a 32-byte hex word")
    body = value[2:] if allow_0x and value[:2] in {"0x", "0X"} else value
    if not _HEX64_RE.fullmatch(body):
        raise SettlementVerificationError("malformed_reply", f"{field} is not a 32-byte hex word")
    return body.lower()


def address_from_topic(word: str) -> str | None:
    """The 20-byte address (40 lowercase hex) of an ABI address topic, or None when the top 12 bytes are dirty."""
    if word[:24] != ZERO_TOPIC_PAD:
        return None
    return word[24:]


# ---------------------------------------------------------------------------------------------- Kaspa network


@dataclass(frozen=True, slots=True)
class KaspaNetwork:
    """One Kaspa network the L1 verifier understands."""

    network_id: str
    address_prefix: str


KASPA_TESTNET_10: Final = KaspaNetwork(network_id="kaspa:testnet-10", address_prefix="kaspatest")
KASPA_MAINNET: Final = KaspaNetwork(network_id="kaspa:mainnet", address_prefix="kaspa")
_KASPA_NETWORK_ALIASES: Final[dict[str, KaspaNetwork]] = {
    "kaspa:testnet-10": KASPA_TESTNET_10,
    "testnet-10": KASPA_TESTNET_10,
    "testnet": KASPA_TESTNET_10,
    "kaspa:mainnet": KASPA_MAINNET,
    "mainnet": KASPA_MAINNET,
}


def resolve_kaspa_network(network: object) -> KaspaNetwork:
    """``kaspa:testnet-10`` / ``testnet-10`` / ``testnet`` or ``kaspa:mainnet`` / ``mainnet``; anything else raises."""
    if isinstance(network, KaspaNetwork):
        return network
    if isinstance(network, str):
        resolved = _KASPA_NETWORK_ALIASES.get(network)
        if resolved is not None:
            return resolved
    raise SettlementVerificationError("unsupported_network", "network must be kaspa:testnet-10 or kaspa:mainnet")


def validate_kaspa_address(address: object, network: KaspaNetwork, field: str = "address") -> str:
    """Strict Kaspa Bech32 validation (``app.pay_addresses`` polymod) bound to ``network``'s address prefix.

    Returns the canonical (lowercase) address. A ``kaspa:`` address on testnet-10, or a ``kaspatest:`` address on
    mainnet, is ``wrong_network``.
    """
    try:
        text = _check_text(address, field)
    except SettlementAddressError as exc:
        raise SettlementVerificationError(f"invalid_{field}", exc.message) from exc
    prefix, separator, body = text.partition(":")
    if not separator or ":" in body:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} must look like '<prefix>:<payload>'")
    if prefix != network.address_prefix:
        if prefix in {KASPA_TESTNET_10.address_prefix, KASPA_MAINNET.address_prefix}:
            raise SettlementVerificationError(
                "wrong_network", f"{field} must start with '{network.address_prefix}:' on {network.network_id}"
            )
        raise SettlementVerificationError(f"invalid_{field}", f"{field} has an unknown Kaspa prefix")
    if body != body.lower() or len(body) <= _KASPA_CHECKSUM_CHARS:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} payload is malformed")
    if any(char not in _KASPA_CHARSET_INDEX for char in body):
        raise SettlementVerificationError(f"invalid_{field}", f"{field} payload is malformed")
    values = [_KASPA_CHARSET_INDEX[char] for char in body]
    if _kaspa_polymod([ord(char) & 0x1F for char in prefix] + [0] + values) != 0:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} checksum does not match")
    payload = _convert_5_to_8(values[:-_KASPA_CHECKSUM_CHARS])
    if not payload:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} payload padding is malformed")
    expected_length = _KASPA_PAYLOAD_BYTES.get(payload[0])
    if expected_length is None or len(payload) - 1 != expected_length or not any(payload[1:]):
        raise SettlementVerificationError(f"invalid_{field}", f"{field} payload is not a spendable address")
    return text


# ---------------------------------------------------------------------------------------------- EVM / Tron


def evm_address_hex(address: object, field: str) -> str:
    """A strictly valid EVM address (EIP-55 checked when mixed case) as 40 lowercase hex characters."""
    try:
        canonical = _validate_evm(_check_text(address, field))
    except SettlementAddressError as exc:
        raise SettlementVerificationError(f"invalid_{field}", exc.message) from exc
    return canonical[2:].lower()


def tron_address_hex(address: object, field: str) -> str:
    """A strictly valid Tron Base58Check address (``0x41`` + 20 bytes) as its 20-byte body, 40 lowercase hex."""
    try:
        text = _validate_tron(_check_text(address, field))
    except SettlementAddressError as exc:
        raise SettlementVerificationError(f"invalid_{field}", exc.message) from exc
    raw = _base58_decode(text)
    if raw is None or len(raw) != 25:  # pragma: no cover - _validate_tron already guarantees this
        raise SettlementVerificationError(f"invalid_{field}", f"{field} is not a Tron address")
    return raw[1:21].hex()


def tron_log_address_hex(value: object) -> str | None:
    """A Tron event-log contract address (20-byte hex, optionally ``41``- or ``0x``-prefixed) as 40 lowercase hex."""
    if not isinstance(value, str):
        return None
    body = value[2:] if value[:2] in {"0x", "0X"} else value
    if len(body) == 42 and body[:2] == "41":
        body = body[2:]
    if not _HEX40_RE.fullmatch(body):
        return None
    return body.lower()
