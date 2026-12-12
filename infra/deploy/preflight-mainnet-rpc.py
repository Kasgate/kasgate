#!/usr/bin/env python3
"""Read-only pre-flight for KasGate Mainnet Beta Option 1 (OVHcloud VPS + EXTERNAL mainnet RPC/REST endpoints).

Probes the four external endpoints a mainnet gateway will depend on and exits 0 only when ALL of them are correct:

  1. Kaspa mainnet wRPC (Borsh)  get_server_info: network == mainnet, isSynced, hasUtxoIndex; prints virtual DAA score
  2. Kaspa mainnet REST          /info/network (kaspa-mainnet), /info/virtual-chain-blue-score, /info/kaspad (isSynced)
  3. Base mainnet EVM JSON-RPC   eth_chainId == 0x2105 (8453)
  4. Tron SOLIDITY mainnet REST  POST /walletsolidity/getblockbynum {"num": 0} -> the Tron mainnet genesis blockID

Strictly read-only: it never writes to a database or Redis, never signs or broadcasts, and never talks to the testnet-10
VPS stack. It fails closed (non-zero exit) on any mismatch, unsynced node, missing UTXO index, malformed or oversized
reply, HTTP error, redirect, timeout or unreachable endpoint. Nothing secret is ever printed: endpoints are shown as
scheme://host[:port] only, exceptions are reduced to their class name, and the Tron API key is only sent as a header.

    python3 infra/deploy/preflight-mainnet-rpc.py                    # public defaults (+ the public wRPC Resolver)
    python3 infra/deploy/preflight-mainnet-rpc.py --env-file infra/.env.mainnet --json

Settings, highest priority first: CLI flag, process environment, --env-file, built-in default.
  KASPA_RPC_URL     wRPC Borsh URL (wss://, or ws:// on loopback). Unset = the public Resolver (preflight only: the
                    gateway's mainnet_strict refuses an empty KASPA_RPC_URL, so pin a URL for the real deployment).
  KASPA_REST_URL    Kaspa REST indexer base URL         (default https://api.kaspa.org)
  BASE_RPC_URL      Base mainnet JSON-RPC URL           (default https://mainnet.base.org)
  TRON_SOLIDITY_URL Tron solidity-node base URL         (default https://api.trongrid.io)
  TRON_API_KEY      optional TronGrid key, sent as the TRON-PRO-API-KEY header over https (or loopback http) only

Exit codes: 0 all checks passed, 1 at least one check failed, 2 bad command line or unreadable env file.
Needs only the Python standard library, plus the kaspa SDK (kaspa==2.1.0, as in apps/gateway/requirements.txt) for
check 1.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, TextIO
from urllib.parse import SplitResult, parse_qsl, urlsplit

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2

DEFAULT_KASPA_REST_URL: Final = "https://api.kaspa.org"
DEFAULT_BASE_RPC_URL: Final = "https://mainnet.base.org"
DEFAULT_TRON_SOLIDITY_URL: Final = "https://api.trongrid.io"
DEFAULT_TIMEOUT_S: Final = 10.0
MAX_TIMEOUT_S: Final = 120.0
MAX_RESPONSE_BYTES: Final = 256 * 1024  # every probed reply is tiny; the gateway itself caps at 2 MiB
MAX_URL_CHARS: Final = 2048

KASPA_MAINNET_NETWORK: Final = "mainnet"  # get_server_info networkId, with any "kaspa:" prefix removed
KASPA_REST_NETWORK_NAME: Final = "kaspa-mainnet"
BASE_CHAIN_ID: Final = 8453  # 0x2105
TRON_MAINNET_GENESIS_BLOCK_ID: Final = "00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc"
TRON_GENESIS_PATH: Final = "/walletsolidity/getblockbynum"
TRON_SOLIDITY_PREFIX: Final = "/walletsolidity/"
MAX_INT63: Final = 2**63 - 1

ENV_KEYS: Final = ("KASPA_RPC_URL", "KASPA_REST_URL", "BASE_RPC_URL", "TRON_SOLIDITY_URL", "TRON_API_KEY")

_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
_METADATA_HOSTS: Final = frozenset({"metadata.google.internal", "metadata", "instance-data"})
_NUMERIC_HOST_RE: Final = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+))*$")
_URL_FORBIDDEN_RE: Final = re.compile(r"[\x00-\x20\x7f-\uffff\\]")
_API_KEY_RE: Final = re.compile(r"^[A-Za-z0-9._~+/=-]{1,256}$")
_QUANTITY_RE: Final = re.compile(r"^0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,15})$")
_TOKEN_RE: Final = re.compile(r"^[a-z0-9:_.-]{1,40}$")
_BLOCK_ID_RE: Final = re.compile(r"^[0-9a-f]{64}$")


class PreflightError(Exception):
    """A failed check. `code` is a stable machine token and `message` a FIXED, secret-free sentence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ------------------------------------------------------------------------------------------------ URL handling


def parse_endpoint(raw: object, *, secure: str, plain: str, allow_query: bool) -> SplitResult:
    """A strictly valid endpoint URL, or PreflightError("invalid_url").

    Requires the `secure` scheme (https / wss); the `plain` one (http / ws) is accepted for loopback hosts only, so an
    API key can never travel in cleartext off the machine. No userinfo, no fragment, no whitespace / control /
    non-ASCII / backslash characters, no metadata, link-local, unspecified or multicast hosts, no ambiguous numeric
    hostnames.
    """

    def bad(reason: str) -> PreflightError:
        return PreflightError("invalid_url", f"endpoint url {reason}")

    if not isinstance(raw, str) or not raw or len(raw) > MAX_URL_CHARS:
        raise bad("must be a non-empty string of at most 2048 characters")
    if _URL_FORBIDDEN_RE.search(raw):
        raise bad("contains whitespace, control, non-ASCII or backslash characters")
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        raise bad("is malformed") from None
    if parts.scheme not in {secure, plain}:
        raise bad(f"must use {secure}://")
    if not host:
        raise bad("has no hostname")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise bad("must not carry userinfo")
    if parts.fragment or "#" in raw:
        raise bad("must not carry a fragment")
    if (parts.query or "?" in raw) and not allow_query:
        raise bad("must not carry a query string")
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
    if parts.scheme == plain and host not in _LOOPBACK_HOSTS:
        raise bad(f"must use {secure}:// (cleartext {plain}:// is only allowed for loopback hosts)")
    return parts


def _safe_host(host: str) -> str:
    """The hostname, unless a label looks like an embedded key (very long or long hex, as with subdomain-keyed RPCs)."""
    labels = []
    for label in host.split("."):
        keyish = len(label) > 32 or (len(label) >= 20 and re.fullmatch(r"[0-9a-fA-F]+", label) is not None)
        labels.append("***" if keyish else label)
    return ".".join(labels)


def safe_endpoint(raw: object) -> str:
    """`scheme://host[:port]` of a URL and NOTHING else (no userinfo, path, query or fragment), or "<invalid-url>"."""
    if not isinstance(raw, str):
        return "<invalid-url>"
    try:
        parts = urlsplit(raw.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "<invalid-url>"
    if not host or parts.scheme not in {"http", "https", "ws", "wss"} or _URL_FORBIDDEN_RE.search(host):
        return "<invalid-url>"
    shown = f"[{host}]" if ":" in host else _safe_host(host)
    return f"{parts.scheme}://{shown}" + (f":{port}" if port else "")


def secret_fragments(raw: object) -> set[str]:
    """Pieces of a configured URL that may be secret (userinfo, query values, long path segments), to scrub output."""
    found: set[str] = set()
    if not isinstance(raw, str):
        return found
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        return found
    for piece in (parts.username, parts.password):
        if piece:
            found.add(piece)
    for _, value in parse_qsl(parts.query, keep_blank_values=False):
        if len(value) >= 4:
            found.add(value)
    for segment in parts.path.split("/"):
        if len(segment) >= 8:
            found.add(segment)
    return found


# ------------------------------------------------------------------------------------------------ HTTP transport


@dataclass(frozen=True)
class HttpRequest:
    method: str
    url: str
    body: bytes | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_bytes: int = MAX_RESPONSE_BYTES


@dataclass(frozen=True)
class HttpResult:
    status: int
    body: bytes


HttpFn = Callable[[HttpRequest], Awaitable[HttpResult]]
KaspaInfoFn = Callable[[str | None, float], Awaitable[tuple[Mapping[str, Any], str | None]]]


def _http_sync(request: HttpRequest) -> HttpResult:
    """One HTTP request: no redirects, a hard body cap checked while reading, a wall-clock deadline."""
    parts = urlsplit(request.url)
    host = parts.hostname or ""
    deadline = time.monotonic() + request.timeout_s
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    conn: http.client.HTTPConnection
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(
            host, parts.port, timeout=request.timeout_s, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(host, parts.port, timeout=request.timeout_s)
    try:
        conn.request(request.method, target, body=request.body, headers=dict(request.headers))
        response = conn.getresponse()
        declared = response.getheader("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > request.max_bytes:
            raise PreflightError("response_too_large", "reply body exceeds the size cap")
        chunks: list[bytes] = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                raise PreflightError("timeout", "request timed out")
            chunk = response.read(min(16 * 1024, request.max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > request.max_bytes:
                raise PreflightError("response_too_large", "reply body exceeds the size cap")
            chunks.append(chunk)
        return HttpResult(status=response.status, body=b"".join(chunks))
    except PreflightError:
        raise
    except TimeoutError:
        raise PreflightError("timeout", "request timed out") from None
    except ssl.SSLError:
        raise PreflightError("tls_error", "TLS handshake or certificate verification failed") from None
    except (OSError, http.client.HTTPException):
        raise PreflightError("unreachable", "endpoint is unreachable") from None
    finally:
        with contextlib.suppress(Exception):
            conn.close()


async def default_http(request: HttpRequest) -> HttpResult:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_http_sync, request), request.timeout_s + 2.0)
    except TimeoutError:
        raise PreflightError("timeout", "request timed out") from None


async def http_json(http: HttpFn, request: HttpRequest) -> Any:
    """Decoded JSON of a 200 reply; any other status (redirects are never followed) or a non-JSON body fails closed."""
    result = await http(request)
    if result.status != 200:
        raise PreflightError("http_status", f"unexpected HTTP status {int(result.status)}")
    if len(result.body) > request.max_bytes:
        raise PreflightError("response_too_large", "reply body exceeds the size cap")
    try:
        return json.loads(result.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PreflightError("malformed_reply", "reply is not valid JSON") from None


# ------------------------------------------------------------------------------------------------ results


@dataclass
class CheckResult:
    name: str
    ok: bool
    endpoint: str
    latency_ms: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "endpoint": self.endpoint,
            "latency_ms": self.latency_ms,
            "detail": self.detail,
            "error": None if self.ok else {"code": self.error_code, "message": self.error},
        }


@dataclass(frozen=True)
class PreflightConfig:
    kaspa_wrpc_url: str | None  # None: the public Resolver picks a node (preflight only)
    kaspa_rest_url: str
    base_rpc_url: str
    tron_solidity_url: str
    tron_api_key: str | None
    timeout_s: float = DEFAULT_TIMEOUT_S

    def secrets(self) -> set[str]:
        found: set[str] = set()
        for url in (self.kaspa_wrpc_url, self.kaspa_rest_url, self.base_rpc_url, self.tron_solidity_url):
            found |= secret_fragments(url)
        if self.tron_api_key:
            found.add(self.tron_api_key)
        return found


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _fail(
    name: str, endpoint: str, started: float, exc: BaseException, detail: dict[str, Any] | None = None
) -> CheckResult:
    if isinstance(exc, PreflightError):
        code, message = exc.code, exc.message
    elif isinstance(exc, TimeoutError):
        code, message = "timeout", "request timed out"
    else:  # never str(exc): it may embed the keyed URL. Only the class name is safe.
        code, message = "unexpected_error", f"unexpected {type(exc).__name__}"
    return CheckResult(name, False, endpoint, _ms(started), detail or {}, code, message)


def _int63(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_INT63 else None


def _token(value: object) -> str | None:
    """A short plain token that is safe to echo (a network name from a reply), else None."""
    return value if isinstance(value, str) and _TOKEN_RE.fullmatch(value) else None


# ------------------------------------------------------------------------------------------------ 1. Kaspa wRPC


def normalize_node_network_id(value: object) -> str | None:
    """Same normalisation as the gateway (kaspa_engine) and infra/node/check-sync.py: lowercase, no "kaspa:" prefix."""
    if not isinstance(value, str):
        return None
    network = value.strip().lower().removeprefix("kaspa:")
    return network or None


RESOLVER_ATTEMPTS: Final = 3  # the public Resolver sometimes hands out a node that never answers (see kaspa_engine)


async def fetch_kaspa_server_info(url: str | None, timeout_s: float) -> tuple[Mapping[str, Any], str | None]:
    """get_server_info over wRPC Borsh (kaspa==2.1.0); url=None uses the public Resolver. Returns (info, node url).

    A pinned URL gets exactly one attempt (it either works or the pre-flight fails); the Resolver gets a few, each with
    a FRESH client, because it can pick a dead node.
    """
    attempts = 1 if url else RESOLVER_ATTEMPTS
    for attempt in range(attempts):
        try:
            return await _server_info_once(url, timeout_s)
        except Exception:
            if attempt + 1 >= attempts:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


async def _server_info_once(url: str | None, timeout_s: float) -> tuple[Mapping[str, Any], str | None]:
    from kaspa import NetworkId, Resolver, RpcClient  # lazy: --help and the HTTP checks work without the SDK

    network_id = NetworkId(KASPA_MAINNET_NETWORK)
    client: Any  # the SDK ships loose stubs; the calls below are the same ones kaspa_engine.py / check-sync.py make
    if url:
        client = RpcClient(url=url, encoding="borsh", network_id=network_id)
    else:
        client = RpcClient(resolver=Resolver(), encoding="borsh", network_id=network_id)
    try:
        await asyncio.wait_for(
            client.connect(block_async_connect=True, timeout_duration=int(timeout_s * 1000)), timeout_s
        )
        info = dict(await asyncio.wait_for(client.get_server_info(), timeout_s))
        used = url or getattr(client, "url", None)
        return info, used if isinstance(used, str) else None
    finally:
        with contextlib.suppress(Exception):  # best-effort cleanup; the verdict is already decided
            await asyncio.wait_for(client.disconnect(), timeout_s)


async def check_kaspa_wrpc(
    url: str | None, timeout_s: float, fetch: KaspaInfoFn = fetch_kaspa_server_info
) -> CheckResult:
    name = "kaspa_wrpc"
    started = time.perf_counter()
    endpoint = "public-resolver" if url is None else safe_endpoint(url)
    detail: dict[str, Any] = {"mode": "resolver" if url is None else "pinned"}
    try:
        if url is not None:
            parse_endpoint(url, secure="wss", plain="ws", allow_query=True)
        try:
            info, used = await asyncio.wait_for(fetch(url, timeout_s), timeout_s * 3 + 2)
        except PreflightError:
            raise
        except ImportError:
            raise PreflightError("sdk_missing", "the kaspa Python SDK (kaspa==2.1.0) is not installed") from None
        except TimeoutError:
            raise PreflightError("timeout", "request timed out") from None
        except Exception:  # never str(exc): the SDK may echo the keyed URL
            raise PreflightError("unreachable", "wRPC endpoint is unreachable or the handshake failed") from None
        if url is None and used:
            endpoint = f"public-resolver -> {safe_endpoint(used)}"
        latency = _ms(started)
        if not isinstance(info, Mapping):
            raise PreflightError("malformed_reply", "get_server_info reply is not an object")
        network = normalize_node_network_id(info.get("networkId"))
        detail.update(
            {
                "network": _token(network),
                "is_synced": info.get("isSynced") is True,
                "is_utxo_indexed": info.get("hasUtxoIndex") is True,
                "virtual_daa_score": _int63(info.get("virtualDaaScore")),
            }
        )
        if network != KASPA_MAINNET_NETWORK:
            raise PreflightError("wrong_network", "node does not report the Kaspa mainnet network")
        if info.get("hasUtxoIndex") is not True:
            raise PreflightError("no_utxo_index", "node does not report hasUtxoIndex=true (kaspad needs --utxoindex)")
        if info.get("isSynced") is not True:
            raise PreflightError("not_synced", "node does not report isSynced=true")
        if detail["virtual_daa_score"] is None:
            raise PreflightError("malformed_reply", "virtualDaaScore is missing or not a valid integer")
        return CheckResult(name, True, endpoint, latency, detail)
    except Exception as exc:
        return _fail(name, endpoint, started, exc, detail)


# ------------------------------------------------------------------------------------------------ 2. Kaspa REST


async def check_kaspa_rest(base_url: str, timeout_s: float, http: HttpFn = default_http) -> CheckResult:
    name = "kaspa_rest"
    started = time.perf_counter()
    endpoint = safe_endpoint(base_url)
    detail: dict[str, Any] = {}
    try:
        parts = parse_endpoint(base_url, secure="https", plain="http", allow_query=False)
        base = base_url.rstrip("/")
        del parts

        async def get(path: str) -> Any:
            return await http_json(
                http, HttpRequest("GET", f"{base}{path}", None, {"Accept": "application/json"}, timeout_s)
            )

        network_reply, blue_reply, kaspad_reply = await asyncio.gather(
            get("/info/network"), get("/info/virtual-chain-blue-score"), get("/info/kaspad")
        )
        latency = _ms(started)
        network = network_reply.get("networkName") if isinstance(network_reply, dict) else None
        detail["network_name"] = _token(network)
        if network != KASPA_REST_NETWORK_NAME:
            raise PreflightError("wrong_network", "REST indexer does not report the kaspa-mainnet network")
        blue = _int63(blue_reply.get("blueScore")) if isinstance(blue_reply, dict) else None
        if blue is None:
            raise PreflightError("malformed_reply", "virtual-chain-blue-score reply has no valid blueScore")
        detail["blue_score"] = blue
        if not isinstance(kaspad_reply, dict) or not isinstance(kaspad_reply.get("isSynced"), bool):
            raise PreflightError("malformed_reply", "/info/kaspad reply has no isSynced boolean")
        detail["is_synced"] = kaspad_reply["isSynced"]
        if kaspad_reply["isSynced"] is not True:
            raise PreflightError("not_synced", "the indexer's kaspad does not report isSynced=true")
        return CheckResult(name, True, endpoint, latency, detail)
    except Exception as exc:
        return _fail(name, endpoint, started, exc, detail)


# ------------------------------------------------------------------------------------------------ 3. Base EVM


async def check_base_evm(rpc_url: str, timeout_s: float, http: HttpFn = default_http) -> CheckResult:
    name = "base_evm_rpc"
    started = time.perf_counter()
    endpoint = safe_endpoint(rpc_url)
    detail: dict[str, Any] = {}
    request_id = 1
    try:
        parse_endpoint(rpc_url, secure="https", plain="http", allow_query=True)
        payload = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "eth_chainId", "params": []}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        reply = await http_json(http, HttpRequest("POST", rpc_url, payload, headers, timeout_s))
        latency = _ms(started)
        if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0":
            raise PreflightError("malformed_reply", "reply is not a JSON-RPC 2.0 object")
        reply_id = reply.get("id")
        if type(reply_id) is not int or reply_id != request_id:
            raise PreflightError("id_mismatch", "JSON-RPC id does not match the request id")
        if "error" in reply:
            raise PreflightError("rpc_error", "the RPC returned a JSON-RPC error object")
        raw = reply.get("result")
        if not isinstance(raw, str) or not _QUANTITY_RE.fullmatch(raw):
            raise PreflightError("malformed_reply", "eth_chainId result is not a canonical hex quantity")
        chain_id = int(raw, 16)
        detail.update({"chain_id": chain_id, "chain_id_hex": hex(chain_id)})
        if chain_id != BASE_CHAIN_ID:
            raise PreflightError("chain_id_mismatch", f"chain id is not Base mainnet ({BASE_CHAIN_ID})")
        return CheckResult(name, True, endpoint, latency, detail)
    except Exception as exc:
        return _fail(name, endpoint, started, exc, detail)


# ------------------------------------------------------------------------------------------------ 4. Tron solidity


async def check_tron_solidity(
    base_url: str,
    api_key: str | None,
    timeout_s: float,
    http: HttpFn = default_http,
    *,
    path: str = TRON_GENESIS_PATH,
) -> CheckResult:
    name = "tron_solidity_rest"
    started = time.perf_counter()
    endpoint = safe_endpoint(base_url)
    detail: dict[str, Any] = {"path": path}
    try:
        if not path.startswith(TRON_SOLIDITY_PREFIX) or not re.fullmatch(r"/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*", path):
            raise PreflightError("not_solidity_path", "only /walletsolidity/... paths (finalized data) may be probed")
        parts = parse_endpoint(base_url, secure="https", plain="http", allow_query=False)
        if {"wallet", "walletsolidity"} & {segment.lower() for segment in parts.path.split("/")}:
            raise PreflightError("not_solidity_path", "the base url must not contain a /wallet or /walletsolidity path")
        if api_key is not None and not _API_KEY_RE.fullmatch(api_key):
            raise PreflightError("invalid_api_key", "TRON_API_KEY must be a short header-safe string")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if api_key:
            headers["TRON-PRO-API-KEY"] = api_key
        body = json.dumps({"num": 0}).encode()
        reply = await http_json(http, HttpRequest("POST", f"{base_url.rstrip('/')}{path}", body, headers, timeout_s))
        latency = _ms(started)
        block_id = reply.get("blockID") if isinstance(reply, dict) else None
        if not isinstance(block_id, str):
            raise PreflightError("malformed_reply", "getblockbynum reply has no blockID")
        block_id = block_id.lower()
        detail["genesis_block_id"] = block_id if _BLOCK_ID_RE.fullmatch(block_id) else None
        detail["genesis_ok"] = block_id == TRON_MAINNET_GENESIS_BLOCK_ID
        if block_id != TRON_MAINNET_GENESIS_BLOCK_ID:
            raise PreflightError("wrong_genesis", "block 0 is not the Tron mainnet genesis block")
        return CheckResult(name, True, endpoint, latency, detail)
    except Exception as exc:
        return _fail(name, endpoint, started, exc, detail)


# ------------------------------------------------------------------------------------------------ orchestration


async def run_preflight(
    config: PreflightConfig, *, http: HttpFn = default_http, kaspa_info: KaspaInfoFn = fetch_kaspa_server_info
) -> list[CheckResult]:
    """All four checks, run concurrently. Never raises: every failure is a CheckResult."""
    timeout = config.timeout_s
    return list(
        await asyncio.gather(
            check_kaspa_wrpc(config.kaspa_wrpc_url, timeout, kaspa_info),
            check_kaspa_rest(config.kaspa_rest_url, timeout, http),
            check_base_evm(config.base_rpc_url, timeout, http),
            check_tron_solidity(config.tron_solidity_url, config.tron_api_key, timeout, http),
        )
    )


def scrub(text: str, secrets: set[str]) -> str:
    """Belt and braces: drop any configured secret fragment that somehow reached the output."""
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def render_human(results: Sequence[CheckResult]) -> str:
    lines = ["KasGate Mainnet Beta Option 1 pre-flight (read-only; external mainnet endpoints)"]
    for r in results:
        latency = "n/a" if r.latency_ms is None else f"{r.latency_ms:g} ms"
        facts = " ".join(
            f"{key}={json.dumps(value) if not isinstance(value, str) else value}" for key, value in r.detail.items()
        )
        status = "PASS" if r.ok else "FAIL"
        lines.append(f"[{status}] {r.name:<18} {r.endpoint}  latency={latency}  {facts}".rstrip())
        if not r.ok:
            lines.append(f"       error={r.error_code}: {r.error}")
    passed = sum(1 for r in results if r.ok)
    lines.append(f"RESULT: {'OK' if passed == len(results) else 'FAILED'} ({passed}/{len(results)} checks passed)")
    return "\n".join(lines)


def render_json(results: Sequence[CheckResult]) -> str:
    payload = {"ok": all(r.ok for r in results), "checks": [r.as_json() for r in results]}
    return json.dumps(payload, indent=2, sort_keys=True)


# ------------------------------------------------------------------------------------------------ CLI


def read_env_file(path: str) -> dict[str, str]:
    """Only the ENV_KEYS from a KEY=VALUE env file (comments, `export`, quotes handled); other lines are dropped."""
    values: dict[str, str] = {}
    text = Path(path).read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.removeprefix("export ").partition("=")
        key = key.strip()
        if key not in ENV_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value.strip()
    return values


def _timeout_arg(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not 0 < value <= MAX_TIMEOUT_S:
        raise argparse.ArgumentTypeError(f"must be in (0, {MAX_TIMEOUT_S:g}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0], allow_abbrev=False)
    parser.add_argument(
        "--env-file",
        help="read KASPA_RPC_URL / KASPA_REST_URL / BASE_RPC_URL / TRON_SOLIDITY_URL / TRON_API_KEY from it",
    )
    parser.add_argument("--json", action="store_true", help="print one JSON document instead of the human summary")
    parser.add_argument(
        "--timeout", type=_timeout_arg, default=DEFAULT_TIMEOUT_S, help="seconds per request (default 10)"
    )
    parser.add_argument("--kaspa-wrpc-url", help="wRPC Borsh URL (default: KASPA_RPC_URL, else the public Resolver)")
    parser.add_argument("--kaspa-rest-url", help=f"Kaspa REST base URL (default {DEFAULT_KASPA_REST_URL})")
    parser.add_argument("--base-rpc-url", help=f"Base mainnet JSON-RPC URL (default {DEFAULT_BASE_RPC_URL})")
    parser.add_argument(
        "--tron-solidity-url", help=f"Tron solidity-node base URL (default {DEFAULT_TRON_SOLIDITY_URL})"
    )
    return parser


def resolve_config(
    args: argparse.Namespace, environ: Mapping[str, str], file_values: Mapping[str, str]
) -> PreflightConfig:
    def pick(flag: str | None, key: str) -> str | None:
        for candidate in (flag, environ.get(key), file_values.get(key)):
            if candidate is not None and candidate.strip():
                return candidate.strip()
        return None

    return PreflightConfig(
        kaspa_wrpc_url=pick(args.kaspa_wrpc_url, "KASPA_RPC_URL"),
        kaspa_rest_url=pick(args.kaspa_rest_url, "KASPA_REST_URL") or DEFAULT_KASPA_REST_URL,
        base_rpc_url=pick(args.base_rpc_url, "BASE_RPC_URL") or DEFAULT_BASE_RPC_URL,
        tron_solidity_url=pick(args.tron_solidity_url, "TRON_SOLIDITY_URL") or DEFAULT_TRON_SOLIDITY_URL,
        tron_api_key=pick(None, "TRON_API_KEY"),
        timeout_s=args.timeout,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    http: HttpFn = default_http,
    kaspa_info: KaspaInfoFn = fetch_kaspa_server_info,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse already printed its (secret-free) usage message
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    file_values: dict[str, str] = {}
    if args.env_file:
        try:
            file_values = read_env_file(args.env_file)
        except (OSError, UnicodeDecodeError):
            print("error: cannot read the env file", file=err)
            return EXIT_USAGE
    config = resolve_config(args, os.environ if environ is None else environ, file_values)
    results = asyncio.run(run_preflight(config, http=http, kaspa_info=kaspa_info))
    text = render_json(results) if args.json else render_human(results)
    print(scrub(text, config.secrets()), file=out)
    return EXIT_OK if all(r.ok for r in results) else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
