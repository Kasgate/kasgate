"""GateKeeper MCP tools: testnet-10 Kaspa data and smart routing through a GateKeeper service.

Every tool calls GATEKEEPER_BASE_URL (a GateKeeper service, or its paid gateway URL) with the server's HTTP client.
Inputs are validated before anything goes out: addresses must be checksummed kaspatest: addresses, transaction ids
64 lowercase hex characters. Answers that name another network than kaspa:testnet-10 are refused.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from typing import Any, Final, TypeVar, cast
from urllib.parse import unquote, urlsplit

import httpx

try:  # mcp 2.x
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef, import-not-found, unused-ignore]

__all__ = [
    "GATEKEEPER_PATHS",
    "GATEKEEPER_TOOLS",
    "NETWORK",
    "register_gatekeeper_tools",
    "validate_gatekeeper_base_url",
    "validate_testnet_address",
    "validate_tx_id",
]

NETWORK: Final = "kaspa:testnet-10"
GATEKEEPER_TOOLS: Final = frozenset(
    {
        "gatekeeper_network_status",
        "gatekeeper_fee_estimate",
        "gatekeeper_address_summary",
        "gatekeeper_tx_summary",
        "gatekeeper_health",
        "gatekeeper_route",
    }
)
GATEKEEPER_PATHS: Final = {
    "network_status": "/v1/gatekeeper/network/status",
    "fee_estimate": "/v1/gatekeeper/fees/estimate",
    "address_summary": "/v1/gatekeeper/addresses/{address}/summary",
    "tx_summary": "/v1/gatekeeper/transactions/{tx_id}/summary",
    "health": "/v1/gatekeeper/health",
    "route": "/v1/gatekeeper/route",
}
PAYMENT_MODES: Final = frozenset({"channel_voucher", "prepaid", "on_chain"})
ROUTE_METHODS: Final = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
MAX_PURPOSE_CHARS: Final = 200
DEFAULT_PURPOSE: Final = "gatekeeper_route"
MAX_ERROR_CHARS: Final = 300

_TX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_RE = _TX_ID_RE
_CHARSET: Final = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_ADDRESS_RE = re.compile(rf"^kaspatest:[{_CHARSET}]{{61,63}}$")
_BAD_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_BAD_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\#]")
_Tool = TypeVar("_Tool", bound=Callable[..., Any])
# Address version byte -> payload length in bytes (Schnorr pubkey, ECDSA pubkey, script hash).
_ADDRESS_PAYLOAD_BYTES: Final = {0: 32, 1: 33, 8: 32}


def _polymod(values: list[int]) -> int:
    checksum = 1
    for value in values:
        top = checksum >> 35
        checksum = ((checksum & 0x07FFFFFFFF) << 5) ^ value
        if top & 0x01:
            checksum ^= 0x98F2BC8E61
        if top & 0x02:
            checksum ^= 0x79B76D99E2
        if top & 0x04:
            checksum ^= 0xF33E5FB3C4
        if top & 0x08:
            checksum ^= 0xAE2EABE2A8
        if top & 0x10:
            checksum ^= 0x1E4F43E470
    return checksum ^ 1


def _from_5bit(values: list[int]) -> list[int] | None:
    accumulator = 0
    bits = 0
    out: list[int] = []
    for value in values:
        accumulator = (accumulator << 5) | value
        bits += 5
        while bits >= 8:
            bits -= 8
            out.append((accumulator >> bits) & 0xFF)
    if bits >= 5 or (accumulator << (8 - bits)) & 0xFF:
        return None
    return out


def validate_testnet_address(address: object) -> str:
    """Accept only a checksummed kaspatest: address (Schnorr or ECDSA public key, or script hash)."""
    if not isinstance(address, str):
        raise ToolError("address must be a string")
    if address.lower().startswith("kaspa:"):
        raise ToolError(
            "mainnet kaspa: addresses are not accepted: GateKeeper serves testnet-10 only (kaspatest:)"
        )
    if not _ADDRESS_RE.fullmatch(address):
        raise ToolError("address must be a lowercase kaspatest: address")
    prefix, _, payload = address.partition(":")
    data = [_CHARSET.index(char) for char in payload]
    if _polymod([ord(char) & 0x1F for char in prefix] + [0] + data) != 0:
        raise ToolError("address checksum is invalid")
    decoded = _from_5bit(data[:-8])
    if not decoded or _ADDRESS_PAYLOAD_BYTES.get(decoded[0]) != len(decoded) - 1:
        raise ToolError("address payload is not a known kaspatest: address type")
    return address


def validate_tx_id(tx_id: object) -> str:
    """Accept only a transaction id of exactly 64 lowercase hex characters."""
    if not isinstance(tx_id, str) or not _TX_ID_RE.fullmatch(tx_id):
        raise ToolError("tx_id must be exactly 64 lowercase hex characters")
    return tx_id


def validate_gatekeeper_base_url(url: str) -> str:
    """Accept an absolute http(s) URL with a host and no credentials, query, fragment or whitespace."""
    parts = urlsplit(url)
    if (
        _BAD_URL_CHARS.search(url)
        or parts.scheme not in {"http", "https"}
        or not parts.hostname
    ):
        raise ValueError(
            "GATEKEEPER_BASE_URL must be an absolute http(s) URL with a host"
        )
    if "@" in parts.netloc or "?" in url or "#" in url:
        raise ValueError(
            "GATEKEEPER_BASE_URL must not carry credentials, a query or a fragment"
        )
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("GATEKEEPER_BASE_URL has an invalid port") from exc
    return url.rstrip("/")


def _validate_route_path(path: object) -> str:
    if path is None:
        path = ""
    if not isinstance(path, str):
        raise ToolError("path must be a string")
    path = path.strip()
    if "://" in path or path.startswith("//") or _BAD_PATH_CHARS.search(path):
        raise ToolError(
            "path must be a relative URL path (optionally with a ?query), without scheme or host"
        )
    raw_path, _, query = path.partition("?")
    segments = [segment for segment in raw_path.split("/") if segment]
    for segment in segments:
        decoded = unquote(unquote(segment))
        if (
            decoded in {".", ".."}
            or "/" in decoded
            or "\\" in decoded
            or "\x00" in decoded
        ):
            raise ToolError("path traversal segments are not allowed")
    cleaned = "/".join(segments)
    return f"{cleaned}?{query}" if query else cleaned


def _strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_route_result(payload: Any, cap_sompi: int) -> dict[str, Any]:
    """The router's RouteResult, checked field by field. Anything off is an error, never passed through."""
    expected = {
        "provider_url",
        "payment_mode",
        "amount_sompi",
        "latency_ms",
        "response_sha256",
        "data",
    }
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ToolError("GateKeeper returned a malformed route result")
    url = payload["provider_url"]
    if not isinstance(url, str):
        raise ToolError("GateKeeper returned a malformed route result: provider_url")
    try:
        validate_gatekeeper_base_url(url)
    except ValueError as exc:
        raise ToolError(
            "GateKeeper returned a malformed route result: provider_url"
        ) from exc
    if payload["payment_mode"] not in PAYMENT_MODES:
        raise ToolError("GateKeeper returned a malformed route result: payment_mode")
    amount = payload["amount_sompi"]
    if not _strict_int(amount) or amount < 0:
        raise ToolError("GateKeeper returned a malformed route result: amount_sompi")
    if amount > cap_sompi:
        raise ToolError(
            f"GateKeeper reported paying {amount} sompi, above the requested cap of {cap_sompi} sompi"
        )
    latency = payload["latency_ms"]
    if (
        isinstance(latency, bool)
        or not isinstance(latency, int | float)
        or not math.isfinite(latency)
        or latency < 0
    ):
        raise ToolError("GateKeeper returned a malformed route result: latency_ms")
    sha = payload["response_sha256"]
    if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
        raise ToolError("GateKeeper returned a malformed route result: response_sha256")
    return dict(payload)


def register_gatekeeper_tools(
    server: Any,
    *,
    base_url: str | None,
    http: Callable[[], httpx.AsyncClient],
    ceiling_sompi: int,
) -> None:
    """Add the six gatekeeper_* tools to server. http returns the shared client (no redirects, configured timeout);
    ceiling_sompi is the server's per-call ceiling, which gatekeeper_route's max_spend_sompi can only lower."""
    if not _strict_int(ceiling_sompi) or ceiling_sompi <= 0:
        raise ValueError("ceiling_sompi must be a positive integer")

    def tool() -> Callable[[_Tool], _Tool]:
        """server.tool() with its type spelled out (the MCP server object is untyped here)."""
        return cast(Callable[[_Tool], _Tool], server.tool())

    def url_for(path: str) -> str:
        if not base_url:
            raise ToolError(
                "GATEKEEPER_BASE_URL is not set on this MCP server; the gatekeeper_* tools are disabled"
            )
        return f"{base_url}{path}"

    async def call(
        method: str, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        url = url_for(path)
        try:
            if payload is None:
                response = await http().request(method, url)
            else:
                response = await http().request(method, url, json=payload)
        except httpx.HTTPError as exc:
            raise ToolError(f"GateKeeper request failed: {type(exc).__name__}") from exc
        if response.status_code == 402:
            raise ToolError(
                "GateKeeper answered 402 payment required: this URL is a paid gateway endpoint; "
                "pay for it with call_with_budget instead"
            )
        if response.status_code != 200:
            raise ToolError(
                f"GateKeeper answered {response.status_code}: {response.text[:MAX_ERROR_CHARS]}"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise ToolError("GateKeeper returned a non-JSON body") from exc
        if isinstance(body, dict) and "network" in body and body["network"] != NETWORK:
            raise ToolError(
                f"GateKeeper answered for network {body['network']!r}; only {NETWORK} is accepted"
            )
        return body

    def as_dict(body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ToolError("GateKeeper returned an unexpected JSON shape")
        return body

    @tool()
    async def gatekeeper_network_status() -> dict[str, Any]:
        """GateKeeper's view of the Kaspa testnet-10 network (DAA score, sync state, peers)."""
        return as_dict(await call("GET", GATEKEEPER_PATHS["network_status"]))

    @tool()
    async def gatekeeper_fee_estimate() -> dict[str, Any]:
        """Current testnet-10 fee-rate estimate (priority, normal and low buckets) from GateKeeper."""
        return as_dict(await call("GET", GATEKEEPER_PATHS["fee_estimate"]))

    @tool()
    async def gatekeeper_address_summary(address: str) -> dict[str, Any]:
        """Balance and activity summary for one kaspatest: address (mainnet kaspa: addresses are refused)."""
        checked = validate_testnet_address(address)
        return as_dict(
            await call(
                "GET", GATEKEEPER_PATHS["address_summary"].format(address=checked)
            )
        )

    @tool()
    async def gatekeeper_tx_summary(tx_id: str) -> dict[str, Any]:
        """Summary of one testnet-10 transaction; tx_id is 64 lowercase hex characters."""
        checked = validate_tx_id(tx_id)
        return as_dict(
            await call("GET", GATEKEEPER_PATHS["tx_summary"].format(tx_id=checked))
        )

    @tool()
    async def gatekeeper_health() -> dict[str, Any]:
        """GateKeeper service health (node connection, router candidates, spend guard)."""
        return as_dict(await call("GET", GATEKEEPER_PATHS["health"]))

    @tool()
    async def gatekeeper_route(
        method: str = "GET",
        path: str = "",
        body: Any = None,
        max_spend_sompi: int | None = None,
        purpose: str = DEFAULT_PURPOSE,
    ) -> dict[str, Any]:
        """Route one request through GateKeeper's smart router: it picks the healthiest, cheapest testnet-10 paid
        endpoint or KasRelay node and pays with a channel voucher, prepaid balance or on-chain payment.

        purpose (1..200 characters, default "gatekeeper_route") labels the spend-guard reservation. max_spend_sompi
        can only lower this server's per-call ceiling. GateKeeper pays from its own spend guard, not
        this server's session budget. Returns the RouteResult: provider_url, payment_mode, amount_sompi, latency_ms,
        response_sha256 and data.
        """
        method = method.upper() if isinstance(method, str) else ""
        if method not in ROUTE_METHODS:
            raise ToolError(f"method must be one of {sorted(ROUTE_METHODS)}")
        cleaned = _validate_route_path(path)
        if max_spend_sompi is None:
            cap = ceiling_sompi
        elif not _strict_int(max_spend_sompi) or max_spend_sompi <= 0:
            raise ToolError(
                "max_spend_sompi must be a positive integer number of sompi"
            )
        else:
            cap = min(max_spend_sompi, ceiling_sompi)
        if (
            not isinstance(purpose, str)
            or not purpose.strip()
            or len(purpose) > MAX_PURPOSE_CHARS
        ):
            raise ToolError(
                f"purpose must be a non-blank string of at most {MAX_PURPOSE_CHARS} characters"
            )
        content: str | None = None
        if body is not None:
            if method == "GET":
                raise ToolError("a GET request cannot carry a body")
            content = body if isinstance(body, str) else json.dumps(body)
        payload = {
            "method": method,
            "path": cleaned,
            "body": content,
            "max_spend_sompi": cap,
            "purpose": purpose,
        }
        result = await call("POST", GATEKEEPER_PATHS["route"], payload)
        return _check_route_result(result, cap)
