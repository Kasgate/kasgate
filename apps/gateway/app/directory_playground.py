"""Public 1-click "Run Free Trial" playground for directory endpoints.

`POST /v1/directory/{slug}/playground-trial` lets a visitor on /directory see one real, read-only GET answer from an
active, publicly listed endpoint that offers free trial calls, without paying and without a terminal. Nothing is
charged, no trial credit is consumed and nothing is settled.

Abuse and safety rules:
* Redis fixed-window limits per client IP and per (client IP, slug), failing closed like every other limiter.
* The endpoint must be active, publicly listed, owned by an active merchant, offer `free_trial_calls > 0` and allow
  GET. A circuit-broken endpoint answers 503 exactly like `/p/{slug}`.
* The upstream call reuses the proxy's own boundary: the self-feed rewrite (only the gateway's configured origin plus a
  clean `/internal/feeds/...` path goes to the loopback feed client), the N6 own-target refusal, and the SSRF-guarded
  upstream client. Redirects are never followed, the whole call is bounded by a short timeout, and the response body is
  read as a stream and cut at 64 KiB on the wire.
* Responses never carry upstream response headers, the stored upstream auth headers, the upstream URL or exception text.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from app.api_routes import DbSession
from app.config import Settings, get_settings
from app.deps import get_http_client, get_redis
from app.models import Endpoint, Merchant
from app.pricing_abuse import circuit_broken_response, is_endpoint_circuit_broken
from app.proxy import RequestRejectedError, build_upstream_url
from app.schemas import SLUG_RE
from app.security import (
    RATE_LIMIT_KEY_PREFIX,
    SelfFeedRejectedError,
    UpstreamTargetForbiddenError,
    allow_own_ip,
    build_self_feed_client,
    check_upstream_target,
    client_ip,
    decrypt_headers,
    is_self_feed_request_url,
    is_upstream_admin,
    resolves_to_own_ip,
    self_feed_target,
)

logger = logging.getLogger("kasgate.playground")

router = APIRouter(prefix="/v1", tags=["public"])

_SLUG_RE: Final = re.compile(SLUG_RE)
NO_STORE: Final = {"Cache-Control": "no-store"}

MAX_REQUEST_BODY_BYTES: Final = 8 * 1024
MAX_QUERY_KEYS: Final = 10
MAX_QUERY_KEY_LENGTH: Final = 64
MAX_QUERY_VALUE_LENGTH: Final = 200
WIRE_BODY_CAP_BYTES: Final = 64 * 1024
PREVIEW_CAP_BYTES: Final = 16 * 1024

RL_PLAYGROUND_IP_PREFIX: Final = "playground_trial_ip"
RL_PLAYGROUND_IP_SLUG_PREFIX: Final = "playground_trial_ip_slug"

# Demo query parameters for built-in feeds that need an argument, used only when the caller sends no query at all.
# Applied when the endpoint's stored upstream is the gateway's own /internal/feeds/<slug>, or when its path is exactly
# /internal/feeds/<slug> on another origin (a merchant endpoint that happens to use the same slug with a different
# upstream path never gets demo parameters).
_KASPA_DEMO_ADDRESS_TESTNET: Final = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
_KASPA_DEMO_ADDRESS_MAINNET: Final = "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5"
# Real confirmed transactions: a Mainnet payment and a Testnet 10 kUSDT (KCC-20) transfer.
_DEMO_TX_ID_MAINNET: Final = "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"
_DEMO_TX_ID_TESTNET: Final = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8"
# Self hosted sample files served by the KasGate web app (apps/web/public).
_SAMPLE_SITE_MAINNET: Final = "https://kasgate.app"
_SAMPLE_SITE_TESTNET: Final = "https://testnet.kasgate.app"


_DEMO_SLUGS: Final = frozenset(
    {
        "weather",
        "dns-whois",
        "domain-security",
        "url-to-markdown",
        "url-screenshot",
        "pdf-to-markdown",
        "rss-to-json",
        "web-metadata",
        "kaspa-address",
        "kaspa-utxos",
        "kaspa-address-txs",
        "kaspa-address-tx-count",
        "kaspa-tx",
        "kaspa-tx-decode",
        "kcc20-decode",
    }
)


def demo_query_for(slug: str, settings: Settings) -> dict[str, str]:
    testnet = settings.kaspa_network != "kaspa:mainnet"
    address = _KASPA_DEMO_ADDRESS_TESTNET if testnet else _KASPA_DEMO_ADDRESS_MAINNET
    tx_id = _DEMO_TX_ID_TESTNET if testnet else _DEMO_TX_ID_MAINNET
    site = _SAMPLE_SITE_TESTNET if testnet else _SAMPLE_SITE_MAINNET
    domain = site.removeprefix("https://")
    defaults: dict[str, dict[str, str]] = {
        "weather": {"city": "Hanoi"},
        "dns-whois": {"domain": domain},
        "domain-security": {"domain": domain},
        "url-to-markdown": {"url": site},
        "url-screenshot": {"url": site},
        "pdf-to-markdown": {"url": f"{site}/sample.pdf"},
        "rss-to-json": {"url": f"{site}/feed.xml"},
        "web-metadata": {"url": site},
        "kaspa-address": {"address": address},
        "kaspa-utxos": {"address": address, "limit": "100"},
        # The generic Testnet 10 sample address has no indexed transactions; use the active public test wallet.
        "kaspa-address-txs": {
            "address": _TESTNET_KUSDT_WALLET if testnet else address,
            "limit": "10",
            "offset": "0",
        },
        "kaspa-address-tx-count": {"address": _TESTNET_KUSDT_WALLET if testnet else address},
        "kaspa-tx": {"txid": tx_id},
        "kaspa-tx-decode": {"tx_id": tx_id},
        "kcc20-decode": {"tx_id": tx_id},
    }
    return dict(defaults.get(slug, {}))


# A public Testnet 10 wallet that repeatedly sends and receives kUSDT transfers. KCC-20 token outputs each have
# their own P2SH address, so this wallet's recent indexer history is a simpler bounded source than node UTXOs.
_TESTNET_KUSDT_WALLET: Final = "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm"
_TESTNET_INDEXER: Final = "https://api-tn10.kaspa.org"
_TN10_KUSDT_COVENANT: Final = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb"
_TX_DEMO_PARAMS: Final = {"kaspa-tx": "txid", "kaspa-tx-decode": "tx_id", "kcc20-decode": "tx_id"}
_DEMO_TX_RE: Final = re.compile(r"^[0-9a-f]{64}$")
DEMO_TX_CACHE_TTL_SECONDS: Final = 600.0
DEMO_TX_FAILURE_TTL_SECONDS: Final = 30.0
_DEMO_LOOKUP_TIMEOUT_SECONDS: Final = 5.0
_DEMO_REQUEST_TIMEOUT_SECONDS: Final = 2.0
_DEMO_HISTORY_LIMIT: Final = 500
_DEMO_MAX_CANDIDATES: Final = 3
_DEMO_MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024


@dataclass
class _DemoTxCache:
    tx_id: str | None = None
    expires_at: float = 0.0
    lock: asyncio.Lock | None = None
    loop: asyncio.AbstractEventLoop | None = None
    listing_refresh: asyncio.Task[str] | None = None
    listing_timed_out: bool = False


_demo_tx_cache = _DemoTxCache()


def _demo_clock() -> float:
    return time.monotonic()


def _has_tn10_kusdt(items: object) -> bool:
    return isinstance(items, list) and any(
        isinstance(item, dict)
        and isinstance(item.get("covenant_id"), str)
        and item["covenant_id"].lower() == _TN10_KUSDT_COVENANT
        for item in items
    )


async def _demo_indexer_json(client: httpx.AsyncClient, url: str) -> Any:
    async with client.stream(
        "GET",
        url,
        timeout=_DEMO_REQUEST_TIMEOUT_SECONDS,
        headers={"accept": "application/json"},
        follow_redirects=False,
    ) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("unexpected indexer status")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > _DEMO_MAX_RESPONSE_BYTES:
                raise ValueError("indexer response too large")
    return json.loads(body)


def _verified_kusdt_transfer(body: object, tx_id: str) -> bool:
    if not isinstance(body, dict):
        return False
    if body.get("transaction_id") != tx_id or body.get("is_accepted") is not True:
        return False
    inputs = body.get("inputs")
    if not isinstance(inputs, list) or not _has_tn10_kusdt(body.get("outputs")):
        return False
    from app.settlement_verifier.kcc20 import Kcc20ParseError, parse_kcc20_signature_script

    for item in inputs:
        if not isinstance(item, dict) or not _has_tn10_kusdt([item]):
            continue
        script = item.get("signature_script")
        if not isinstance(script, str):
            continue
        try:
            parsed = parse_kcc20_signature_script(script)
        except (Kcc20ParseError, ValueError):
            continue
        if parsed is not None and parsed.role == "leader":
            return True
    return False


async def _lookup_testnet_demo_tx(client: httpx.AsyncClient) -> str | None:
    query = urlencode(
        {
            "limit": str(_DEMO_HISTORY_LIMIT),
            "fields": "transaction_id,block_time,is_accepted,outputs",
        }
    )
    history = await _demo_indexer_json(
        client, f"{_TESTNET_INDEXER}/addresses/{_TESTNET_KUSDT_WALLET}/full-transactions?{query}"
    )
    if not isinstance(history, list):
        return None
    candidates: dict[str, int] = {}
    for item in history[:_DEMO_HISTORY_LIMIT]:
        if not isinstance(item, dict) or item.get("is_accepted") is not True:
            continue
        tx_id = item.get("transaction_id")
        block_time = item.get("block_time")
        if (
            isinstance(tx_id, str)
            and _DEMO_TX_RE.fullmatch(tx_id)
            and isinstance(block_time, int)
            and not isinstance(block_time, bool)
            and _has_tn10_kusdt(item.get("outputs"))
        ):
            candidates[tx_id] = block_time
    ordered = sorted(candidates, key=lambda tx_id: candidates[tx_id], reverse=True)
    for tx_id in ordered[:_DEMO_MAX_CANDIDATES]:
        body = await _demo_indexer_json(
            client,
            f"{_TESTNET_INDEXER}/transactions/{tx_id}?inputs=true&outputs=true&resolve_previous_outpoints=light",
        )
        if _verified_kusdt_transfer(body, tx_id):
            return tx_id
    return None


async def _testnet_demo_tx(client: httpx.AsyncClient) -> str:
    cache = _demo_tx_cache
    if cache.tx_id is not None and _demo_clock() < cache.expires_at:
        return cache.tx_id
    loop = asyncio.get_running_loop()
    if cache.lock is None or cache.loop is not loop:
        cache.lock = asyncio.Lock()
        cache.loop = loop
    async with cache.lock:
        if cache.tx_id is not None and _demo_clock() < cache.expires_at:
            return cache.tx_id
        resolved: str | None = None
        try:
            async with asyncio.timeout(_DEMO_LOOKUP_TIMEOUT_SECONDS):
                resolved = await _lookup_testnet_demo_tx(client)
        except Exception as exc:
            logger.warning("playground Testnet 10 demo transaction lookup failed: %s", type(exc).__name__)
        cache.tx_id = resolved or _DEMO_TX_ID_TESTNET
        cache.expires_at = _demo_clock() + (
            DEMO_TX_CACHE_TTL_SECONDS if resolved is not None else DEMO_TX_FAILURE_TTL_SECONDS
        )
        return cache.tx_id


async def resolve_demo_query_for(slug: str, settings: Settings, client: httpx.AsyncClient) -> dict[str, str]:
    """Resolve the shared transaction demo at request time on Testnet 10; other defaults remain static."""
    query = demo_query_for(slug, settings)
    param = _TX_DEMO_PARAMS.get(slug)
    if settings.kaspa_network == "kaspa:testnet-10" and param is not None:
        query[param] = await _testnet_demo_tx(client)
    return query


_DEMO_LISTING_WAIT_SECONDS: Final = 0.3


def needs_listing_demo_tx(slugs: Iterable[str], settings: Settings) -> bool:
    return settings.kaspa_network == "kaspa:testnet-10" and any(slug in _TX_DEMO_PARAMS for slug in slugs)


def _consume_listing_refresh(task: asyncio.Task[str]) -> None:
    if not task.cancelled():
        task.exception()


async def listing_demo_tx(settings: Settings, client: httpx.AsyncClient | None) -> str | None:
    """One bounded read of the shared playground transaction for all examples in a Testnet 10 response."""
    if settings.kaspa_network != "kaspa:testnet-10":
        return None
    try:
        cache = _demo_tx_cache
        if cache.tx_id is not None and _demo_clock() < cache.expires_at:
            value: str | None = cache.tx_id
        else:
            if client is None:
                return _DEMO_TX_ID_TESTNET
            loop = asyncio.get_running_loop()
            task = cache.listing_refresh
            if task is None or task.done() or task.get_loop() is not loop:
                task = loop.create_task(_testnet_demo_tx(client))
                task.add_done_callback(_consume_listing_refresh)
                cache.listing_refresh = task
                cache.listing_timed_out = False
            if cache.listing_timed_out:
                return _DEMO_TX_ID_TESTNET
            # The lookup keeps running after a short wait so that later responses can use its cached result.
            done, _ = await asyncio.wait({task}, timeout=_DEMO_LISTING_WAIT_SECONDS)
            if not done:
                cache.listing_timed_out = True
                return _DEMO_TX_ID_TESTNET
            value = task.result()
        if isinstance(value, str) and _DEMO_TX_RE.fullmatch(value):
            return value
    except Exception as exc:
        logger.warning("listing Testnet 10 demo transaction lookup failed: %s", type(exc).__name__)
    return _DEMO_TX_ID_TESTNET


# GateKeeper answers 404 on its base path; its read only network status lives under this subpath.
_GATEKEEPER_SLUG: Final = "gatekeeper"
_GATEKEEPER_DEMO_PATH: Final = "l1/network"


def demo_path_for(slug: str, upstream_url: str) -> str:
    """Subpath appended for a built-in listing whose base path has no GET answer. Empty for everything else."""
    if slug != _GATEKEEPER_SLUG:
        return ""
    try:
        path = httpx.URL(upstream_url).path
    except httpx.InvalidURL:
        return ""
    if "/l1/" in path or path.rstrip("/").endswith("/health"):
        return ""
    return _GATEKEEPER_DEMO_PATH


def _json(status_code: int, content: Any, headers: Mapping[str, str] | None = None) -> JSONResponse:
    merged = dict(NO_STORE)
    if headers:
        merged.update(headers)
    return JSONResponse(status_code=status_code, content=content, headers=merged)


def _error(status_code: int, code: str, detail: str, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return _json(status_code, {"detail": detail, "code": code}, headers)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


class QueryInvalidError(ValueError):
    pass


def _coerce_query_value(value: object) -> str:
    """Accept primitive JSON values and stringify them: bool -> "true"/"false", int -> str, finite float -> str.

    `bool` is checked before `int` because `bool` subclasses `int`. `None`, non finite floats, nested objects and
    arrays are rejected; the length and control character checks run on the stringified value afterwards.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise QueryInvalidError("query values must be finite numbers or strings")
        return str(value)
    raise QueryInvalidError("query values must be strings, numbers or booleans")


def validate_query(raw: object) -> dict[str, str]:
    """`query`: an object of at most 10 string keys (1..64 chars) to string, number or boolean values.

    Primitive numbers and booleans are coerced to strings; the resulting value must be 0..200 chars. No control chars.
    """
    if not isinstance(raw, dict):
        raise QueryInvalidError("query must be an object of string keys and string values")
    if len(raw) > MAX_QUERY_KEYS:
        raise QueryInvalidError(f"query may have at most {MAX_QUERY_KEYS} keys")
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise QueryInvalidError("query keys must be strings")
        value = _coerce_query_value(value)
        if not 1 <= len(key) <= MAX_QUERY_KEY_LENGTH:
            raise QueryInvalidError(f"query keys must be 1 to {MAX_QUERY_KEY_LENGTH} characters")
        if len(value) > MAX_QUERY_VALUE_LENGTH:
            raise QueryInvalidError(f"query values must be at most {MAX_QUERY_VALUE_LENGTH} characters")
        if _has_control_chars(key) or _has_control_chars(value):
            raise QueryInvalidError("query keys and values may not contain control characters")
        cleaned[key] = value
    return cleaned


async def _read_request_query(request: Request) -> dict[str, str]:
    """Parse the optional JSON body. Empty body, `{}` and `{"query": {}}` all mean "no query"."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_REQUEST_BODY_BYTES:
        raise QueryInvalidError("request body is too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BODY_BYTES:
            raise QueryInvalidError("request body is too large")
        chunks.append(chunk)
    body = b"".join(chunks)
    if not body.strip():
        return {}
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise QueryInvalidError("request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise QueryInvalidError("request body must be a JSON object")
    if set(payload) - {"query"}:
        raise QueryInvalidError("only the 'query' field is accepted")
    query = payload.get("query")
    if query is None:
        return {}
    return validate_query(query)


async def _hit(redis: Redis, key: str, limit: int, window: int) -> int | None:
    """Count one hit; return Retry-After seconds when over the limit, else None. Raises 503 when Redis is down and
    the limiter fails closed."""
    from fastapi import HTTPException, status

    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, window, nx=True)
            pipe.ttl(key)
            count, _, ttl = await pipe.execute()
    except RedisError as exc:
        if get_settings().rate_limit_fail_closed:
            logger.error("playground rate limiter unavailable; rejecting request", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="service temporarily unavailable",
                headers={"Retry-After": "5", **NO_STORE},
            ) from exc
        logger.warning("playground rate limiter unavailable; allowing request", exc_info=True)
        return None
    if int(count) > limit:
        return int(ttl) if int(ttl) > 0 else window
    return None


async def enforce_playground_limits(redis: Redis, ip: str, slug: str) -> JSONResponse | None:
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return None
    window = settings.playground_trial_window_seconds
    checks = (
        (
            f"{RATE_LIMIT_KEY_PREFIX}{RL_PLAYGROUND_IP_PREFIX}:ip:{ip}",
            settings.playground_trial_per_ip_per_window,
        ),
        (
            f"{RATE_LIMIT_KEY_PREFIX}{RL_PLAYGROUND_IP_SLUG_PREFIX}:ip:{ip}:slug:{slug}",
            settings.playground_trial_per_ip_slug_per_window,
        ),
    )
    for key, limit in checks:
        retry_after = await _hit(redis, key, limit, window)
        if retry_after is not None:
            return _error(
                429,
                "rate_limited",
                "Too many playground requests; retry later.",
                {"Retry-After": str(retry_after)},
            )
    return None


def _literal_private_host(host: str) -> bool:
    """Defence in depth in front of the guarded transport: refuse literal non-public IPs and localhost names."""
    lowered = host.strip("[]").lower()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(lowered.split("%", 1)[0])
    except ValueError:
        return False
    from app.security import is_forbidden_ip

    return is_forbidden_ip(ip)


@dataclass
class _Fetched:
    status_code: int
    content_type: str
    body: bytes
    wire_truncated: bool


class _UpstreamTimeout(Exception):
    pass


class _UpstreamFailure(Exception):
    pass


@dataclass(frozen=True)
class _Target:
    slug: str
    upstream_url: str
    merchant_id: uuid.UUID
    upstream_headers_encrypted: bytes | None


def _is_builtin_feed_path(upstream_url: str, slug: str) -> bool:
    """True when the stored upstream path is exactly /internal/feeds/<slug>, whatever origin it was registered with.

    Demo defaults are keyed by slug and harmless, so a built-in feed registered on an origin other than
    PUBLIC_BASE_URL (for example an older registration) still gets its demo query.
    """
    if slug not in _DEMO_SLUGS:
        return False
    try:
        path = urlsplit(upstream_url).path
    except ValueError:
        return False
    return path.rstrip("/") == f"/internal/feeds/{slug}"


def _is_builtin_gatekeeper(endpoint: Endpoint) -> bool:
    """Only the platform operated GateKeeper listing gets the demo subpath."""
    return endpoint.slug == _GATEKEEPER_SLUG and is_upstream_admin(endpoint.merchant_id, get_settings())


def _is_own_feed(upstream_url: str, settings: Settings) -> bool:
    try:
        built = build_upstream_url(upstream_url, "", "")
        return (
            self_feed_target(
                upstream_url, built, public_base_url=settings.public_base_url, port=settings.self_feed_port
            )
            is not None
        )
    except (SelfFeedRejectedError, httpx.InvalidURL, RequestRejectedError):
        return False


async def _fetch(
    client: httpx.AsyncClient, endpoint: _Target, query: Mapping[str, str], path_suffix: str = ""
) -> _Fetched:
    settings = get_settings()
    encoded = urlencode(list(query.items()))
    try:
        url = build_upstream_url(endpoint.upstream_url, path_suffix, encoded)
    except (RequestRejectedError, httpx.InvalidURL) as exc:
        raise _UpstreamFailure("bad upstream url") from exc
    try:
        own_feed = self_feed_target(
            endpoint.upstream_url, url, public_base_url=settings.public_base_url, port=settings.self_feed_port
        )
    except SelfFeedRejectedError as exc:
        raise _UpstreamFailure("unclean self-feed url") from exc
    own_ip_allowed = False
    if own_feed is None:
        # Same N6 check as proxy._refuse_own_target, applied to the stored endpoint target.
        try:
            check_upstream_target(str(url.copy_with(query=None)), endpoint.merchant_id, settings)
        except UpstreamTargetForbiddenError as exc:
            raise _UpstreamFailure("own target refused") from exc
        if not is_upstream_admin(endpoint.merchant_id, settings) and await resolves_to_own_ip(
            url.host, url.port or (443 if url.scheme == "https" else 80), settings
        ):
            raise _UpstreamFailure("own target refused")
        if not is_upstream_admin(endpoint.merchant_id, settings) and _literal_private_host(url.host):
            raise _UpstreamFailure("private upstream host refused")
        own_ip_allowed = is_upstream_admin(endpoint.merchant_id, settings)
    else:
        url = own_feed
    try:
        merchant_headers = decrypt_headers(endpoint.upstream_headers_encrypted)
    except ValueError as exc:
        raise _UpstreamFailure("upstream credentials unavailable") from exc
    headers = {k: v for k, v in merchant_headers.items() if k.lower() not in {"host", "content-length"}}
    headers["accept-encoding"] = "identity"

    timeout = min(settings.playground_trial_timeout_seconds, 10.0)

    async def run(active: httpx.AsyncClient) -> _Fetched:
        request = active.build_request("GET", url, headers=headers)
        response = await active.send(request, stream=True, follow_redirects=False)
        try:
            # Never read or inflate a compressed body: only unencoded (or explicitly identity) responses are read,
            # as raw wire bytes, under the hard cap.
            encoding = response.headers.get("content-encoding", "").strip().lower()
            if encoding not in ("", "identity"):
                raise _UpstreamFailure("compressed upstream response refused")
            chunks: list[bytes] = []
            size = 0
            truncated = False
            # Test transports hand back an already buffered response; its stored content is the raw wire body
            # (never decoded, because nothing read it). Streamed responses are read raw, never decompressed.
            buffered = getattr(response, "_content", None)
            raw_chunks: AsyncIterator[bytes]
            raw_chunks = _one_chunk(buffered) if isinstance(buffered, bytes) else response.aiter_raw()
            async for chunk in raw_chunks:
                remaining = WIRE_BODY_CAP_BYTES - size
                if len(chunk) > remaining:
                    chunks.append(chunk[:remaining])
                    truncated = True
                    break
                chunks.append(chunk)
                size += len(chunk)
            content_type = response.headers.get("content-type", "")
            return _Fetched(response.status_code, content_type, b"".join(chunks), truncated)
        finally:
            await response.aclose()

    try:
        async with asyncio.timeout(timeout):
            if own_feed is None:
                with allow_own_ip(own_ip_allowed):
                    return await run(client)
            if not is_self_feed_request_url(url, settings.self_feed_port):
                raise _UpstreamFailure("not a self-feed url")
            async with build_self_feed_client(settings.self_feed_port, timeout) as feed_client:
                return await run(feed_client)
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise _UpstreamTimeout() from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise _UpstreamFailure(type(exc).__name__) from exc


async def _one_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data


def _preview(body: bytes) -> tuple[str, bool]:
    cut = body[:PREVIEW_CAP_BYTES]
    truncated = len(body) > PREVIEW_CAP_BYTES
    return cut.decode("utf-8", errors="ignore" if truncated else "replace"), truncated


def _is_json(content_type: str) -> bool:
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def render_body(fetched: _Fetched) -> tuple[Any, bool]:
    if fetched.wire_truncated or len(fetched.body) > PREVIEW_CAP_BYTES:
        text, _ = _preview(fetched.body)
        return text, True
    if _is_json(fetched.content_type) or not fetched.content_type:
        try:
            return json.loads(fetched.body), False
        except (ValueError, UnicodeDecodeError):
            pass
    text, truncated = _preview(fetched.body)
    return text, truncated


@router.post("/directory/{slug}/playground-trial")
async def playground_trial(
    slug: str,
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> JSONResponse:
    if not _SLUG_RE.fullmatch(slug):
        return _error(400, "invalid_slug", "Invalid endpoint slug.")
    try:
        query = await _read_request_query(request)
    except QueryInvalidError as exc:
        return _error(422, "invalid_query", str(exc))

    limited = await enforce_playground_limits(redis, client_ip(request), slug)
    if limited is not None:
        return limited

    row = (
        await session.execute(
            select(Endpoint)
            .join(Merchant, Merchant.id == Endpoint.merchant_id)
            .where(
                Endpoint.slug == slug,
                Endpoint.is_active.is_(True),
                Endpoint.is_public_listed.is_(True),
                Endpoint.free_trial_calls > 0,
                Merchant.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if row is None or "GET" not in row.allowed_methods:
        return _error(404, "endpoint_not_found", "No public trial endpoint with this slug.")
    endpoint = row
    if is_endpoint_circuit_broken(endpoint):
        broken = circuit_broken_response(endpoint)
        broken.headers["Cache-Control"] = "no-store"
        return broken

    settings = get_settings()
    path_suffix = ""
    use_demo = False
    if not query:
        if _is_own_feed(endpoint.upstream_url, settings) or _is_builtin_feed_path(endpoint.upstream_url, slug):
            query = demo_query_for(slug, settings)
            use_demo = True
        elif _is_builtin_gatekeeper(endpoint):
            path_suffix = demo_path_for(slug, endpoint.upstream_url)

    # Copy what the outbound call needs, then release the DB connection (rollback expires ORM rows).
    target = _Target(
        slug=endpoint.slug,
        upstream_url=endpoint.upstream_url,
        merchant_id=endpoint.merchant_id,
        upstream_headers_encrypted=endpoint.upstream_headers_encrypted,
    )
    await session.rollback()

    started = time.monotonic()

    if use_demo and settings.kaspa_network == "kaspa:testnet-10" and slug in _TX_DEMO_PARAMS:
        query = await resolve_demo_query_for(slug, settings, client)

    def elapsed_ms() -> int:
        return max(0, int((time.monotonic() - started) * 1000))

    try:
        fetched = await _fetch(client, target, query, path_suffix)
    except _UpstreamTimeout:
        return _json(
            504,
            {"detail": "Upstream request timed out.", "code": "upstream_timeout", "latency_ms": elapsed_ms()},
        )
    except _UpstreamFailure as exc:
        logger.warning("playground upstream failed for %s: %s", slug, exc)
        return _json(
            502,
            {"detail": "Upstream request failed.", "code": "upstream_error", "latency_ms": elapsed_ms()},
        )
    latency = elapsed_ms()
    if fetched.status_code >= 500:
        logger.warning("playground upstream for %s answered HTTP %s", slug, fetched.status_code)
        return _json(
            502,
            {"detail": "Upstream request failed.", "code": "upstream_error", "latency_ms": latency},
        )
    body, truncated = render_body(fetched)
    media = fetched.content_type.split(";", 1)[0].strip().lower()[:100]
    return _json(
        200,
        {
            "slug": slug,
            "upstream_status": fetched.status_code,
            "latency_ms": latency,
            "content_type": media,
            "body": body,
            "truncated": truncated,
            "trial_mode": "playground",
        },
    )
