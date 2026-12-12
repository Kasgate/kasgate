"""Shared, pure helpers for the Wave 4B settlement verifier: errors, strict integer / hex parsing, and address
validation for the three chains the 3-hash settlement rail touches (Kaspa, Base/EVM, Tron).

All chain crypto is re-used from ``app.pay_addresses`` (Kaspa Bech32 polymod, EIP-55 Keccak-256, Tron Base58Check);
nothing here re-implements a checksum. Everything is fail closed: any malformed value raises
``SettlementVerificationError`` with a machine-readable ``code``.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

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

MAX_RESPONSE_BYTES: Final = 2 * 1024 * 1024  # 2 MiB cap on any RPC / REST / Tron HTTP reply body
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


# ---------------------------------------------------------------------------------------------- HTTP endpoints

_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
_METADATA_HOSTS: Final = frozenset({"metadata.google.internal", "metadata", "instance-data"})
_NUMERIC_HOST_RE: Final = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+))*$")
_URL_FORBIDDEN_RE: Final = re.compile(r"[\x00-\x20\x7f-\uffff\\]")
MAX_URL_CHARS: Final = 2048


def validate_endpoint_url(url: object, *, allow_loopback_http: bool = True, allow_query: bool = True) -> str:
    """A strictly valid HTTP(S) endpoint URL, or `SettlementVerificationError("invalid_url")`.

    Requires scheme `https` (`http` only for the loopback hosts `127.0.0.1`, `localhost`, `::1` and only when
    `allow_loopback_http`; so a secret such as a Tron API key can never travel in cleartext off the machine); a
    hostname; no userinfo; no fragment (and no query unless `allow_query`); no whitespace / control / non-ASCII /
    backslash characters; no link-local (`169.254.0.0/16`, `fe80::/10`, incl. the cloud metadata IP), unspecified or
    multicast IP literal (also in IPv4-mapped IPv6 form); no ambiguous numeric hostname (`2852039166`, `0xa9fea9fe`).
    """

    def bad(reason: str) -> SettlementVerificationError:
        return SettlementVerificationError("invalid_url", f"endpoint url {reason}")

    if not isinstance(url, str) or not url or len(url) > MAX_URL_CHARS:
        raise bad("must be a non-empty string of at most 2048 characters")
    if _URL_FORBIDDEN_RE.search(url):
        raise bad("contains whitespace, control, non-ASCII or backslash characters")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError as exc:
        raise bad("is malformed") from exc
    if parts.scheme not in {"https", "http"}:
        raise bad("must use https")
    if not host:
        raise bad("has no hostname")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise bad("must not carry userinfo")
    if parts.fragment or "#" in url:
        raise bad("must not carry a fragment")
    if (parts.query or "?" in url) and not allow_query:
        raise bad("must not carry a query")
    host = host.lower().rstrip(".")
    if host in _METADATA_HOSTS:
        raise bad("points at a metadata host")
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC_HOST_RE.fullmatch(host):
            raise bad("has an ambiguous numeric hostname") from None
    if literal is not None:
        mapped = getattr(literal, "ipv4_mapped", None)
        for candidate in (literal, mapped):
            if candidate is not None and (
                candidate.is_link_local or candidate.is_unspecified or candidate.is_multicast
            ):
                raise bad("points at a link-local, unspecified or multicast address")
    if parts.scheme == "http" and not (allow_loopback_http and host in _LOOPBACK_HOSTS):
        raise bad("must use https (cleartext http is only allowed for explicit loopback hosts)")
    return url


_validate_endpoint_url = validate_endpoint_url


async def capped_http_json(
    method: str,
    url: str,
    *,
    client: httpx.AsyncClient | None,
    timeout_s: float,
    label: str,
    unavailable_code: str,
    params: dict[str, str] | None = None,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
    allow_404: bool = False,
) -> tuple[int, Any]:
    """One HTTP request whose body is read with a hard cap of `MAX_RESPONSE_BYTES` BEFORE any JSON parsing.

    Returns `(status, decoded_json)` for a 200, `(404, None)` for a 404 when `allow_404`. Redirects are never
    followed. Any other status is `unavailable_code`; an oversized body is `response_too_large`; a body that is not
    JSON is `malformed_reply`. Error messages carry only the exception CLASS name (never `str(exc)` or the URL, which
    may embed an RPC key).
    """

    async def run(active: httpx.AsyncClient) -> tuple[int, bytes]:
        async with active.stream(
            method,
            url,
            params=params,
            json=json_body,
            headers=headers,
            timeout=timeout_s,
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if status != 200 and not (allow_404 and status == 404):
                return status, b""
            declared = response.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                raise SettlementVerificationError("response_too_large", f"{label} reply is too large")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise SettlementVerificationError("response_too_large", f"{label} reply is too large")
                chunks.append(chunk)
            return status, b"".join(chunks)

    try:
        if client is not None:
            status, body = await run(client)
        else:
            async with httpx.AsyncClient(timeout=timeout_s) as fresh:
                status, body = await run(fresh)
    except httpx.HTTPError as exc:
        raise SettlementVerificationError(unavailable_code, f"{label} request failed ({type(exc).__name__})") from None
    if allow_404 and status == 404:
        return 404, None
    if status != 200:
        raise SettlementVerificationError(unavailable_code, f"{label} answered HTTP {status}")
    try:
        return 200, json.loads(body)
    except ValueError:
        raise SettlementVerificationError("malformed_reply", f"{label} reply is not JSON") from None
