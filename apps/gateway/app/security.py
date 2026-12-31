"""API-key handling, upstream-secret encryption, and the upstream SSRF guard."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Literal, cast
from urllib.parse import unquote, urlsplit

import httpcore
import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from kaspa import PublicKey, verify_message
from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings, get_settings
from app.deps import get_db_session, get_redis
from app.models import Merchant
from app.private402 import raw_headers_encrypted
from app.schemas import (
    AUTH_PURPOSE,
    HEADER_AGENT_BUDGET_KEY,
    HEADER_CHANNEL_VOUCHER,
    HEADER_FAILED_DELIVERY_CREDIT,
    HEADER_K402_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    HEADER_PREPAID_RECEIPT,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
    HEADER_TRIAL_CALL,
    HEADER_TRIAL_LIMIT,
    HEADER_TRIAL_OFFER,
    HEADER_TRIAL_RECEIPT,
    HEADER_TRIAL_REMAINING,
    HEADER_X_PAYMENT,
    NONCE_RE,
    PAYOUT_LINK_PURPOSE,
    REGISTER_PURPOSE,
    STEP_UP_PURPOSE,
    X402ErrorBody,
    build_auth_challenge,
)
from app.schemas import (
    NAT64_WELL_KNOWN as NAT64_WELL_KNOWN,
)
from app.schemas import (
    is_forbidden_ip as is_forbidden_ip,
)

logger = logging.getLogger("kasgate.security")

API_KEY_PREFIX = "kg_"
SESSION_TOKEN_PREFIX = "kgs_"  # noqa: S105 - a token-type prefix, not a credential
API_KEY_MIN_LENGTH = len(API_KEY_PREFIX) + 16
API_KEY_MAX_LENGTH = 128
SESSION_KEY_PREFIX = "kasgate:session:"
SESSION_INDEX_PREFIX = "kasgate:sessions:"
SESSION_REVOKE_ATTEMPTS = 5

HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
PAYMENT_HEADERS: frozenset[str] = frozenset(
    {
        HEADER_PAYMENT_REQUIRED.lower(),
        HEADER_PAYMENT_SIGNATURE.lower(),
        HEADER_X_PAYMENT.lower(),
        HEADER_PAYMENT_RESPONSE.lower(),
        HEADER_K402_PAYMENT.lower(),
        HEADER_PREPAID_DEBIT.lower(),
        HEADER_PREPAID_RECEIPT.lower(),
        HEADER_AGENT_BUDGET_KEY.lower(),
        HEADER_TRIAL_OFFER.lower(),
        HEADER_TRIAL_CALL.lower(),
        HEADER_TRIAL_RECEIPT.lower(),
        HEADER_TRIAL_LIMIT.lower(),
        HEADER_TRIAL_REMAINING.lower(),
        HEADER_FAILED_DELIVERY_CREDIT.lower(),
        HEADER_RESPONSE_HASH.lower(),
        HEADER_RECEIPT.lower(),
        HEADER_CHANNEL_VOUCHER.lower(),
        # MPP (method="kaspa"): gateway-emitted Payment-Receipt; an upstream copy is never relayed.
        "payment-receipt",
    }
)
FORBIDDEN_UPSTREAM_HEADER_NAMES: frozenset[str] = (
    HOP_BY_HOP_HEADERS | PAYMENT_HEADERS | frozenset({"host", "content-length", "accept-encoding"})
)
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
HEADER_VALUE_MAX_LENGTH = 4096

_bearer_scheme = HTTPBearer(
    auto_error=False, description="KasGate merchant API key (kg_...) or dashboard session (kgs_...)"
)


# ---------------------------------------------------------------- API keys


def generate_api_key() -> str:
    return f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def generate_session_token() -> str:
    return f"{SESSION_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def session_digest(token: str) -> str:
    return hash_api_key(token)


def session_key(token: str) -> str:
    return f"{SESSION_KEY_PREFIX}{session_digest(token)}"


def session_index_key(merchant_id: uuid.UUID) -> str:
    """`kasgate:sessions:{merchant_id}`: the set of that merchant's live session digests (for logout-all)."""
    return f"{SESSION_INDEX_PREFIX}{merchant_id}"


def _text(value: bytes | str) -> str:
    return value.decode("ascii") if isinstance(value, bytes) else value


async def prune_session_index(redis: Redis, merchant_id: uuid.UUID) -> list[str]:
    """Drop members whose `kasgate:session:{digest}` key has expired or been deleted; return the live digests."""
    index = session_index_key(merchant_id)
    members = sorted(_text(member) for member in await cast(Awaitable[set[Any]], redis.smembers(index)))
    if not members:
        return []
    async with redis.pipeline(transaction=False) as pipe:
        for digest in members:
            pipe.exists(f"{SESSION_KEY_PREFIX}{digest}")
        flags = await pipe.execute()
    live = [digest for digest, present in zip(members, flags, strict=True) if present]
    stale = [digest for digest, present in zip(members, flags, strict=True) if not present]
    if stale:
        await cast(Awaitable[int], redis.srem(index, *stale))
    return live


async def create_session(redis: Redis, merchant_id: uuid.UUID) -> tuple[str, datetime]:
    """Issue a `kgs_` session and index it; return (token, expiry).

    One MULTI/EXEC stores `kasgate:session:{sha256(token)}` -> merchant id (EX `session_ttl_seconds`), adds the digest
    to `kasgate:sessions:{merchant_id}` and re-arms that set's expiry to the same TTL. The new session always has the
    longest remaining life, so the set never expires before any session it lists. Stale members are pruned on the way.
    """
    ttl = get_settings().session_ttl_seconds
    token = generate_session_token()
    index = session_index_key(merchant_id)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(session_key(token), str(merchant_id), ex=ttl)
        pipe.sadd(index, session_digest(token))
        pipe.expire(index, ttl)
        await pipe.execute()
    try:
        await prune_session_index(redis, merchant_id)
    except RedisError:
        logger.warning("could not prune the session index of %s", merchant_id, exc_info=True)
    return token, datetime.now(UTC) + timedelta(seconds=ttl)


async def revoke_session(redis: Redis, merchant_id: uuid.UUID, token: str) -> None:
    """Log out one session: delete `kasgate:session:{digest}` and remove the digest from the merchant's set."""
    async with redis.pipeline(transaction=True) as pipe:
        pipe.delete(session_key(token))
        pipe.srem(session_index_key(merchant_id), session_digest(token))
        await pipe.execute()


async def revoke_all_sessions(redis: Redis, merchant_id: uuid.UUID) -> int:
    """Delete every session of `merchant_id` and the index itself; return how many session keys existed.

    The index is WATCHed while its members are read, so a session issued concurrently makes the MULTI/EXEC retry
    instead of being left behind unlisted. Sessions that exist but are not in the set cannot occur: `create_session`
    writes both in one transaction.
    """
    index = session_index_key(merchant_id)
    async with redis.pipeline(transaction=True) as pipe:
        for _ in range(SESSION_REVOKE_ATTEMPTS):
            try:
                await pipe.watch(index)
                members = [_text(member) for member in await cast(Awaitable[set[Any]], pipe.smembers(index))]
                pipe.multi()  # type: ignore[no-untyped-call]
                for digest in members:
                    pipe.delete(f"{SESSION_KEY_PREFIX}{digest}")
                pipe.delete(index)
                results = await pipe.execute()
            except WatchError:
                continue
            return sum(int(count) for count in results[:-1])
    raise RedisError("could not revoke sessions: the session index kept changing")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _merchant_for_session(token: str, session: AsyncSession, redis: Redis) -> Merchant | None:
    try:
        raw = await redis.get(session_key(token))
    except RedisError as exc:
        logger.error("session store unavailable", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="service temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from exc
    if raw is None:
        return None
    try:
        merchant_id = uuid.UUID(str(raw))
    except ValueError:
        return None
    return (await session.execute(select(Merchant).where(Merchant.id == merchant_id))).scalar_one_or_none()


def get_bearer_token(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme)) -> str:
    """The raw `Authorization: Bearer` token (401 when absent); used by routes that act on the credential itself."""
    if credentials is None:
        raise _unauthorized("missing bearer token")
    return credentials.credentials.strip()


async def get_current_merchant(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
    redis: Redis = Depends(get_redis),
) -> Merchant:
    """Resolve `Authorization: Bearer kg_<api key>` (hash lookup) or `kgs_<session>` (Redis session) to a merchant."""
    if credentials is None:
        raise _unauthorized("missing bearer token")
    token = credentials.credentials.strip()
    if not API_KEY_MIN_LENGTH <= len(token) <= API_KEY_MAX_LENGTH or not token.isascii():
        raise _unauthorized("invalid API key")
    merchant: Merchant | None
    if token.startswith(SESSION_TOKEN_PREFIX):
        merchant = await _merchant_for_session(token, session, redis)
        if merchant is None:
            raise _unauthorized("invalid or expired session")
    elif token.startswith(API_KEY_PREFIX):
        digest = hash_api_key(token)
        merchant = (await session.execute(select(Merchant).where(Merchant.api_key_hash == digest))).scalar_one_or_none()
        if merchant is None or not hmac.compare_digest(merchant.api_key_hash, digest):
            raise _unauthorized("invalid API key")
    else:
        raise _unauthorized("invalid API key")
    if not merchant.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="merchant account is disabled")
    return merchant


# ---------------------------------------------------------------- upstream header encryption


def get_fernet() -> Fernet:
    return Fernet(get_settings().encryption_key.encode("ascii"))


def validate_upstream_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Reject header names/values that could smuggle requests or override gateway-controlled headers."""
    cleaned: dict[str, str] = {}
    seen: set[str] = set()
    for name, value in headers.items():
        if not HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid upstream header name: {name!r}")
        lowered = name.lower()
        if lowered in FORBIDDEN_UPSTREAM_HEADER_NAMES:
            raise ValueError(f"upstream header {name!r} is managed by the gateway and cannot be set")
        if lowered in seen:
            raise ValueError(f"duplicate upstream header: {name!r}")
        if len(value) > HEADER_VALUE_MAX_LENGTH or any(
            ord(ch) < 0x20 and ch != "\t" or ord(ch) == 0x7F for ch in value
        ):
            raise ValueError(f"invalid value for upstream header {name!r}")
        seen.add(lowered)
        cleaned[name] = value
    return cleaned


def encrypt_headers(headers: Mapping[str, str]) -> bytes | None:
    if not headers:
        return None
    payload = json.dumps(dict(headers), separators=(",", ":"), sort_keys=True).encode("utf-8")
    return get_fernet().encrypt(payload)


def decrypt_headers(token: bytes | None) -> dict[str, str]:
    if not token:
        return {}
    try:
        raw = get_fernet().decrypt(bytes(token))
    except InvalidToken as exc:
        raise ValueError("upstream headers cannot be decrypted with the configured ENCRYPTION_KEY") from exc
    data = json.loads(raw)
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError("decrypted upstream headers are malformed")
    return {str(k): str(v) for k, v in data.items()}


# ---------------------------------------------------------------- SSRF guard


class UpstreamBlockedError(Exception):
    """Raised when an upstream host resolves to a non-public address."""


# Whether the current upstream call may connect to the gateway's own public IP(s) (GATEWAY_PUBLIC_IPS). Only an
# admin-flagged merchant's call sets it (see allow_own_ip); everything else, webhooks included, is refused AT CONNECT
# TIME on the very addresses the socket is opened to, so a DNS answer that flips between the request-time check and the
# connect (rebinding) cannot reach the gateway itself.
_own_ip_allowed: ContextVar[bool] = ContextVar("kasgate_own_ip_allowed", default=False)


@contextmanager
def allow_own_ip(allowed: bool) -> Iterator[None]:
    token = _own_ip_allowed.set(allowed)
    try:
        yield
    finally:
        _own_ip_allowed.reset(token)


async def _getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
    """DNS lookup seam: the one place the upstream guard talks to the resolver (replaced in tests)."""
    loop = asyncio.get_running_loop()
    return await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)


async def resolve_public_address(host: str, port: int) -> str:
    """Resolve `host` at request time and return one address; fail if ANY resolved address is non-public.

    Names such as `*.nip.io` or `localtest.me` resolve to private or loopback addresses and are refused here, as are
    literal IPs outside `is_global` (for example 100.64.0.0/10). The caller connects to the returned IP itself.
    """
    try:
        infos = await _getaddrinfo(host.strip("[]"), port)
    except socket.gaierror as exc:
        raise UpstreamBlockedError(f"cannot resolve upstream host {host!r}") from exc
    addresses: list[str] = []
    own = frozenset() if _own_ip_allowed.get() else own_ips()
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        if is_forbidden_ip(ipaddress.ip_address(address)):
            raise UpstreamBlockedError(f"upstream host {host!r} resolves to a non-public address")
        if own and _is_own_ip(address, own):
            raise UpstreamBlockedError(f"upstream host {host!r} resolves to this gateway's own public IP")
        addresses.append(address)
    if not addresses:
        raise UpstreamBlockedError(f"upstream host {host!r} has no addresses")
    return addresses[0]


class _GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connects to the validated IP itself, so DNS rebinding cannot swap in a private address."""

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            address = await resolve_public_address(host, port)
        except UpstreamBlockedError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        return await self._inner.connect_tcp(
            address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not permitted for upstream requests")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _GuardedPoolTransport(httpx.AsyncHTTPTransport):
    """One guarded httpx transport: its own connection pool backed by its own guarded network backend."""

    def __init__(self, limits: httpx.Limits) -> None:
        super().__init__(limits=limits, retries=0, http2=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=True,
            http2=False,
            network_backend=_GuardedNetworkBackend(),
        )


class GuardedTransport(httpx.AsyncBaseTransport):
    """httpx transport whose TCP connections only ever go to public IP addresses.

    Idle keep-alive connections are pooled by origin (scheme, host, port), and a pooled connection is reused without
    calling `connect_tcp`, so the connect-time own-IP check would not run on it. Admin-flagged calls
    (`allow_own_ip(True)`) may legitimately open connections to the gateway's own public IP(s). To stop a later
    non-admin call to the same origin from riding such an idle socket, each privilege level gets its own pool:
    requests are routed to the admin pool or the default pool by the current `allow_own_ip` context, so a non-admin
    request can only ever reuse connections that were themselves opened under the non-admin (own-IP refused) check.
    """

    def __init__(self, limits: httpx.Limits | None = None) -> None:
        effective = limits or httpx.Limits(max_connections=200, max_keepalive_connections=50)
        self._default_transport = _GuardedPoolTransport(effective)
        self._admin_transport = _GuardedPoolTransport(effective)

    def _pool_for_call(self) -> httpx.AsyncHTTPTransport:
        return self._admin_transport if _own_ip_allowed.get() else self._default_transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._pool_for_call().handle_async_request(request)

    async def aclose(self) -> None:
        """Close both pools; the second is closed even if closing the first fails."""
        try:
            await self._default_transport.aclose()
        finally:
            await self._admin_transport.aclose()


WEBHOOK_MAX_CONNECTIONS = 50


def build_webhook_client(timeout_seconds: float) -> httpx.AsyncClient:
    """Outbound client for merchant webhooks: the same SSRF guard as upstream calls (every resolved address must be
    public and the socket goes to the validated IP), no redirects, no proxy settings from the environment."""
    return httpx.AsyncClient(
        transport=GuardedTransport(
            limits=httpx.Limits(max_connections=WEBHOOK_MAX_CONNECTIONS, max_keepalive_connections=10)
        ),
        timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 5.0)),
        follow_redirects=False,
        trust_env=False,
    )


def build_upstream_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=GuardedTransport(),
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=False,
        trust_env=False,
    )


# ---------------------------------------------------------------- self-feed: the gateway calling its own feeds

# A paid-feed endpoint's upstream_url is the gateway's own public origin + /internal/feeds/<feed>. Fetched through the
# public address that is a hairpin through the Cloudflare edge (challenges, loopback-unreachable), so exactly that shape
# is rewritten to the gateway's own loopback listener. The SSRF guard is NOT relaxed for anything else: the rewrite is
# decided here from the gateway's configured origin and a strictly validated path, and the only client that may reach
# loopback is SelfFeedTransport, which refuses every URL except http://127.0.0.1:<port>/internal/feeds/<clean path>.

SELF_FEED_PATH = "/internal/feeds"
SELF_FEED_LOOPBACK_HOST: Final = "127.0.0.1"
SELF_FEED_MAX_SEGMENTS: Final = 4
_SELF_FEED_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_DEFAULT_PORTS: Final[dict[str, int]] = {"http": 80, "https": 443}


class SelfFeedRejectedError(Exception):
    """The upstream URL claims the gateway's own origin and /internal/feeds but is not a clean self-feed URL."""


def _effective_port(url: httpx.URL) -> int | None:
    return url.port if url.port is not None else _DEFAULT_PORTS.get(url.scheme)


def _same_origin(a: httpx.URL, b: httpx.URL) -> bool:
    return a.scheme == b.scheme and a.host == b.host and _effective_port(a) == _effective_port(b)


def _clean_self_feed_path(path: str, *, allow_bare: bool) -> bool:
    """True for `/internal/feeds/<seg>[/<seg>...]`: ASCII segments of letters, digits, `_` and `-` only.

    No dot segments, no percent escapes, no backslashes, no empty segments, no query or fragment. `allow_bare` also
    accepts the prefix itself (with or without a trailing slash), for an endpoint base URL a path suffix is appended to.
    """
    if not path.isascii() or not path.startswith(SELF_FEED_PATH):
        return False
    rest = path[len(SELF_FEED_PATH) :]
    if rest in {"", "/"}:
        return allow_bare
    if not rest.startswith("/"):
        return False
    segments = rest[1:].split("/")
    return len(segments) <= SELF_FEED_MAX_SEGMENTS and all(_SELF_FEED_SEGMENT_RE.fullmatch(s) for s in segments)


def _is_self_feed_attempt(path: str) -> bool:
    return path == SELF_FEED_PATH or path.startswith(SELF_FEED_PATH + "/")


def self_feed_target(
    raw_upstream_url: str, built_url: httpx.URL, *, public_base_url: str, port: int
) -> httpx.URL | None:
    """The loopback URL for a self-feed upstream, `None` when the endpoint is not a self-feed one.

    `raw_upstream_url` is the stored endpoint URL, `built_url` the request URL built from it (path suffix and query
    added). Only the gateway's configured `public_base_url` origin (scheme, host and port all equal) followed by a clean
    `/internal/feeds/...` path is rewritten to `http://127.0.0.1:<port>/internal/feeds/...` (query kept). Any other
    origin or path returns `None` and goes through the normal SSRF-guarded client unchanged. An URL that DOES claim the
    gateway's origin and /internal/feeds but carries userinfo, a backslash, dot or percent-encoded segments, or any
    other unclean path raises `SelfFeedRejectedError`.
    """
    try:
        own = httpx.URL(public_base_url)
        raw = httpx.URL(raw_upstream_url)
    except httpx.InvalidURL:
        return None
    if not _same_origin(raw, own):
        return None
    raw_path = urlsplit(raw_upstream_url).path
    if not _is_self_feed_attempt(raw_path):
        return None
    if raw.userinfo or "\\" in raw_upstream_url or not _clean_self_feed_path(raw_path, allow_bare=True):
        raise SelfFeedRejectedError("the upstream URL is not a clean /internal/feeds/ URL of this gateway")
    built_path = built_url.raw_path.split(b"?", 1)[0].decode("ascii", "replace")
    if not _same_origin(built_url, own) or not _clean_self_feed_path(built_path, allow_bare=False):
        raise SelfFeedRejectedError("the request path is not a clean /internal/feeds/ path")
    return httpx.URL(scheme="http", host=SELF_FEED_LOOPBACK_HOST, port=port, raw_path=built_url.raw_path)


def is_self_feed_request_url(url: httpx.URL, port: int) -> bool:
    """True only for `http://127.0.0.1:<port>/internal/feeds/<clean path>` (no userinfo)."""
    path = url.raw_path.split(b"?", 1)[0].decode("ascii", "replace")
    return (
        url.scheme == "http"
        and url.host == SELF_FEED_LOOPBACK_HOST
        and url.port == port
        and not url.userinfo
        and _clean_self_feed_path(path, allow_bare=False)
    )


class SelfFeedTransport(httpx.AsyncBaseTransport):
    """Plain loopback transport that refuses every request except a clean self-feed one (defence in depth)."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.AsyncHTTPTransport(retries=0, http2=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not is_self_feed_request_url(request.url, self._port):
            raise httpx.ConnectError("the self-feed transport only connects to the gateway's own /internal/feeds/")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def build_self_feed_client(port: int, timeout_seconds: float) -> httpx.AsyncClient:
    """Client for the gateway's own /internal/feeds/* on loopback: no redirects, no environment proxies."""
    return httpx.AsyncClient(
        transport=SelfFeedTransport(port),
        timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 2.0)),
        follow_redirects=False,
        trust_env=False,
    )


# ---------------------------------------------------------------- N6: the gateway's own origin / internal paths

INTERNAL_PATH_PREFIX: Final = "/_"
_MAX_UNQUOTE_ROUNDS: Final = 5


class UpstreamTargetForbiddenError(ValueError):
    """A merchant upstream targets the gateway itself (own origin, hostname or IP) or an internal /_* path on it."""


def normalized_upstream_path(path: str) -> str:
    """The path as a lenient server would route it: percent-decoded until stable, backslashes as slashes, repeated
    slashes collapsed, "." and ".." segments resolved (never above the root), any ;params kept on the segment."""
    decoded = path
    for _ in range(_MAX_UNQUOTE_ROUNDS):
        unquoted = unquote(decoded)
        if unquoted == decoded:
            break
        decoded = unquoted
    decoded = decoded.replace("\\", "/")
    segments: list[str] = []
    for segment in decoded.split("/"):
        stripped = segment.strip()
        if stripped in {"", "."}:
            continue
        if stripped == "..":
            if segments:
                segments.pop()
            continue
        segments.append(stripped)
    return "/" + "/".join(segments)


def is_internal_path(path: str) -> bool:
    """True for any path that routes to /_* (/_kasrelay/, /_gatekeeper/, /_demo-seller/, ...), however encoded.

    Only meaningful against the gateway itself (see check_upstream_target): third-party hosts may use /_* paths."""
    return normalized_upstream_path(path).startswith(INTERNAL_PATH_PREFIX)


def _clean_host(host: str | None) -> str:
    return (host or "").strip().strip("[]").rstrip(".").lower()


def own_hostnames(settings: Settings | None = None) -> frozenset[str]:
    """The gateway's own public hostnames: configured names + the hosts of PUBLIC_BASE_URL / KASGATE_PUBLIC_ORIGIN."""
    settings = settings or get_settings()
    names = {_clean_host(name) for name in settings.gateway_public_hostnames}
    for origin in (settings.public_base_url, settings.kasgate_public_origin):
        if origin:
            names.add(_clean_host(urlsplit(origin).hostname))
    names.discard("")
    # Loopback names are refused by the general SSRF guard already; never treat them as the public identity.
    return frozenset(name for name in names if name not in {"localhost", "127.0.0.1", "::1"})


def own_ips(settings: Settings | None = None) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    settings = settings or get_settings()
    found: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for raw in settings.gateway_public_ips:
        try:
            found.add(ipaddress.ip_address(raw.strip()))
        except ValueError:
            logger.error("GATEWAY_PUBLIC_IPS entry %r is not an IP address; ignored", raw)
    return frozenset(found)


def _is_own_ip(address: str, ips: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip in ips


def _matches_own_host(host: str, names: frozenset[str]) -> bool:
    return any(host == name or host.endswith("." + name) for name in names)


def _is_loopback_host(host: str) -> bool:
    """localhost names and loopback / unspecified IP literals (127.0.0.0/8, ::1, 0.0.0.0, ::, mapped forms)."""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def is_upstream_admin(merchant_id: uuid.UUID | None, settings: Settings | None = None) -> bool:
    """Explicitly admin-flagged platform merchants (UPSTREAM_ADMIN_MERCHANT_IDS) may target the gateway itself."""
    settings = settings or get_settings()
    return merchant_id is not None and merchant_id in set(settings.upstream_admin_merchant_ids)


def is_clean_self_feed_url(url: str, settings: Settings | None = None) -> bool:
    """The one legitimate self-target: PUBLIC_BASE_URL's exact origin + a clean /internal/feeds/... path."""
    settings = settings or get_settings()
    try:
        own = httpx.URL(settings.public_base_url)
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    if not _same_origin(parsed, own) or parsed.userinfo or "\\" in url:
        return False
    return _clean_self_feed_path(urlsplit(url).path, allow_bare=True)


def check_upstream_target(url: str, merchant_id: uuid.UUID | None, settings: Settings | None = None) -> None:
    """N6: refuse a merchant upstream that targets the gateway itself, or an internal /_* path ON the gateway itself.

    Raises `UpstreamTargetForbiddenError`. Admin-flagged merchants are exempt; the clean self-feed URL is allowed
    for everyone (and is never a /_* path). The /_* block is scoped to the gateway's own public hostnames, own public
    IPs and loopback: an external third-party upstream may legitimately use /_search, /_next/data and the like.
    (A hostname that merely RESOLVES to an own IP is refused outright at request time, see resolves_to_own_ip.)
    """
    settings = settings or get_settings()
    if is_upstream_admin(merchant_id, settings):
        return
    parts = urlsplit(url)
    host = _clean_host(parts.hostname)
    own_host = _matches_own_host(host, own_hostnames(settings))
    own_ip = _is_own_ip(host, own_ips(settings))
    if (own_host or own_ip or _is_loopback_host(host)) and is_internal_path(parts.path):
        raise UpstreamTargetForbiddenError("upstream_url may not target an internal /_* path on this gateway")
    if is_clean_self_feed_url(url, settings):
        return
    if own_host:
        raise UpstreamTargetForbiddenError("upstream_url may not target this gateway's own public hostname")
    if own_ip:
        raise UpstreamTargetForbiddenError("upstream_url may not target this gateway's own public IP")


async def resolves_to_own_ip(host: str, port: int, settings: Settings | None = None) -> bool:
    """Request-time check that a hostname does not resolve to one of GATEWAY_PUBLIC_IPS (no-op when none are set).

    A resolver failure returns False: the guarded client resolves again and fails closed on its own.
    """
    ips = own_ips(settings)
    if not ips:
        return False
    host = _clean_host(host)
    if _is_own_ip(host, ips):
        return True
    try:
        infos = await _getaddrinfo(host, port)
    except (socket.gaierror, UnicodeError):
        return False
    return any(_is_own_ip(str(info[4][0]), ips) for info in infos)


# ---------------------------------------------------------------- wallet-signature login / registration

AUTH_CHALLENGE_TTL_SECONDS = 300
AUTH_KEY_PREFIX = "kasgate:auth:"
AuthPurpose = Literal["login", "register", "payout_link", "step_up"]
_PURPOSE_TEXT: dict[AuthPurpose, str] = {
    "login": AUTH_PURPOSE,
    "register": REGISTER_PURPOSE,
    "payout_link": PAYOUT_LINK_PURPOSE,
    "step_up": STEP_UP_PURPOSE,
}
_KASPA_NETWORK_NAME: dict[str, str] = {"kaspa:testnet-10": "testnet", "kaspa:mainnet": "mainnet"}
_NONCE_PATTERN = re.compile(NONCE_RE)


@dataclass(frozen=True)
class AuthChallengeData:
    purpose: AuthPurpose
    address: str
    nonce: str
    expires_at: datetime
    message: str


def auth_domain() -> str:
    """`urlsplit(PUBLIC_BASE_URL).netloc` lowercased: the domain every signed challenge is bound to."""
    return urlsplit(get_settings().public_base_url).netloc.lower()


def _build_auth_message(purpose: AuthPurpose, address: str, nonce: str, expires_at: datetime) -> str:
    return build_auth_challenge(_PURPOSE_TEXT[purpose], auth_domain(), address, nonce, expires_at)


def new_auth_challenge(purpose: AuthPurpose, address: str, now: datetime | None = None) -> AuthChallengeData:
    moment = now or datetime.now(UTC)
    expires_at = moment.astimezone(UTC).replace(microsecond=0) + timedelta(seconds=AUTH_CHALLENGE_TTL_SECONDS)
    nonce = secrets.token_hex(16)
    return AuthChallengeData(
        purpose=purpose,
        address=address,
        nonce=nonce,
        expires_at=expires_at,
        message=_build_auth_message(purpose, address, nonce, expires_at),
    )


def parse_auth_challenge(message: str) -> AuthChallengeData:
    """Parse a challenge produced by `new_auth_challenge`; raises ValueError unless it is byte-identical to one."""
    lines = message.split("\n")
    prefixes = ("Domain: ", "Purpose: ", "Address: ", "Nonce: ", "Expires: ")
    if len(lines) != 6 or lines[0] != "KasGate":
        raise ValueError("malformed auth challenge")
    if not all(line.startswith(prefix) for line, prefix in zip(lines[1:], prefixes, strict=True)):
        raise ValueError("malformed auth challenge")
    _, purpose_text, address, nonce, expires = (
        line[len(prefix) :] for line, prefix in zip(lines[1:], prefixes, strict=True)
    )
    purposes = [name for name, text in _PURPOSE_TEXT.items() if text == purpose_text]
    if not purposes or not _NONCE_PATTERN.fullmatch(nonce):
        raise ValueError("malformed auth challenge purpose or nonce")
    expires_at = datetime.fromisoformat(expires)
    if expires_at.tzinfo is None:
        raise ValueError("auth challenge expiry has no timezone")
    parsed = AuthChallengeData(
        purpose=purposes[0], address=address, nonce=nonce, expires_at=expires_at.astimezone(UTC), message=message
    )
    if _build_auth_message(parsed.purpose, address, nonce, parsed.expires_at) != message:
        raise ValueError("auth challenge is not in canonical form for this domain")
    return parsed


def auth_challenge_key(purpose: AuthPurpose, address: str, nonce: str) -> str:
    return f"{AUTH_KEY_PREFIX}{purpose}:{address}:{nonce}"


def _check_wallet_signature(message: str, signature_hex: str, public_key_hex: str, expected_address: str) -> bool:
    try:
        public_key = PublicKey(public_key_hex)
        network = _KASPA_NETWORK_NAME[get_settings().kaspa_network]
        derived = str(public_key.to_address(network).to_string()).lower()
        if not hmac.compare_digest(derived, expected_address.lower()):
            return False
        return bool(verify_message(message, signature_hex, public_key))
    except Exception:
        return False


async def verify_wallet_signature(message: str, signature_hex: str, public_key_hex: str, expected_address: str) -> bool:
    """True only if `signature_hex` signs `message` AND the public key derives exactly `expected_address`."""
    return await asyncio.to_thread(_check_wallet_signature, message, signature_hex, public_key_hex, expected_address)


async def consume_wallet_proof(
    redis: Redis,
    *,
    purpose: AuthPurpose,
    address: str,
    challenge: str,
    public_key: str,
    signature: str,
) -> bool:
    """True only for a live, unused challenge of `purpose` for `address` that the wallet signed.

    The challenge is single use: it is consumed (GETDEL) whenever it parses, and the signature check always runs, so
    the work done and the outcome are the same however the proof fails. Raises 503 when Redis is unavailable.
    """
    parsed: AuthChallengeData | None
    try:
        parsed = parse_auth_challenge(challenge)
    except ValueError:
        parsed = None
    challenge_ok = False
    if parsed is not None:
        try:
            stored = await redis.getdel(auth_challenge_key(parsed.purpose, parsed.address, parsed.nonce))
        except RedisError as exc:
            logger.exception("could not consume auth challenge")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="login is temporarily unavailable",
                headers={"Retry-After": "5"},
            ) from exc
        challenge_ok = (
            stored is not None
            and hmac.compare_digest(str(stored), challenge)
            and parsed.purpose == purpose
            and parsed.address == address
            and parsed.expires_at > datetime.now(UTC)
        )
    signature_ok = await verify_wallet_signature(challenge, signature, public_key, address)
    return challenge_ok and signature_ok


# ---------------------------------------------------------------- rate limiting (fixed window, Redis)

RATE_LIMIT_KEY_PREFIX = "kasgate:rl:"


@dataclass(frozen=True)
class RateLimit:
    """A fixed-window rule. `limit_setting` names the `Settings` field holding the per-window maximum."""

    route: str
    limit_setting: str
    window_seconds: int


RATE_LIMIT_CREATE_MERCHANT = RateLimit("merchants", "rl_merchant_create_per_hour", 3600)
RATE_LIMIT_AUTH_CHALLENGE = RateLimit("auth_challenge", "rl_auth_challenge_per_minute", 60)
RATE_LIMIT_AUTH_VERIFY = RateLimit("auth_verify", "rl_auth_verify_per_minute", 60)
RATE_LIMIT_UNPAID_PROXY = RateLimit("proxy_unpaid", "rl_unpaid_proxy_per_minute", 60)
# CONTRACT v2.12: free trial calls actually served, per client IP (anti-abuse on top of the per-endpoint daily cap).
RATE_LIMIT_TRIAL_CALLS = RateLimit("trial_calls", "rl_trial_calls_per_ip_per_hour", 3600)
# Webhook test-fire, per merchant: each call makes an outbound HTTPS request to the merchant's URL right away.
RATE_LIMIT_WEBHOOK_TEST = RateLimit("webhook_test", "rl_webhook_test_per_minute", 60)


RATE_LIMITED_MESSAGE = "rate limit exceeded; retry later"


class RateLimited(Exception):
    """The limiter rejected this request. The app handler turns it into a 429 X402ErrorBody (`rate_limited`)."""

    def __init__(self, retry_after: int, message: str = RATE_LIMITED_MESSAGE) -> None:
        self.retry_after = retry_after
        self.message = message

    def response(self) -> JSONResponse:
        content = X402ErrorBody(error="rate_limited", message=self.message).model_dump(mode="json")
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=content,
            headers={"Retry-After": str(self.retry_after)},
        )


# Public receipt lookups, per client IP.
RATE_LIMIT_RECEIPT_LOOKUP = RateLimit("receipt_lookup", "rl_receipt_lookup_per_minute", 60)
RATE_LIMIT_PREPAID_REFUND = RateLimit("prepaid_refund", "rl_prepaid_refund_per_minute", 60)
# Per merchant (not per IP): POST /v1/prepaid/refunds/{id}/payout.
RATE_LIMIT_REFUND_PAYOUT = RateLimit("refund_payout", "rl_refund_payout_per_merchant_per_minute", 60)
RATE_LIMIT_EMAIL_OTP_REQUEST_IP = RateLimit("email_otp_req_ip", "rl_email_otp_request_per_ip_per_minute", 60)
RATE_LIMIT_EMAIL_OTP_REQUEST_EMAIL = RateLimit("email_otp_req_email", "rl_email_otp_request_per_email_per_15m", 900)
RATE_LIMIT_EMAIL_OTP_VERIFY_IP = RateLimit("email_otp_ver_ip", "rl_email_otp_verify_per_ip_per_minute", 60)
RATE_LIMIT_EMAIL_OTP_VERIFY_EMAIL = RateLimit("email_otp_ver_email", "rl_email_otp_verify_per_email_per_15m", 900)
RATE_LIMIT_PASSKEY_AUTH = RateLimit("passkey_auth", "rl_passkey_auth_per_minute", 60)
RATE_LIMIT_PAYOUT_UPDATE = RateLimit("payout_update", "rl_payout_update_per_merchant_per_hour", 3600)


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    """The client IP for rate limits: the TCP peer, or, when the peer is a configured trusted proxy
    (`TRUSTED_PROXY_IPS`), the right-most X-Forwarded-For hop that is not itself a trusted proxy.

    X-Forwarded-For from any other peer is ignored, so a buyer cannot pick their own rate-limit bucket.
    """
    peer = request.client.host if request.client is not None else "unknown"
    networks = get_settings().trusted_proxy_networks
    peer_ip = _parse_ip(peer)
    if not networks or peer_ip is None or not any(peer_ip in net for net in networks):
        return peer
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    client = peer
    for hop in reversed([part for part in forwarded.split(",") if part.strip()]):
        hop_ip = _parse_ip(hop)
        if hop_ip is None:
            break
        client = str(hop_ip)
        if not any(hop_ip in net for net in networks):
            break
    return client


# kasgate-private-402-v1: request-state key holding the hashed rate-limit subject of an encrypted request.
PRIVATE_RATE_LIMIT_STATE: Final = "kasgate_private_rate_limit_subject"


class _DailySecret:
    """A random per-process secret that rotates at each UTC midnight; it is never stored or logged."""

    def __init__(self) -> None:
        self._day: date | None = None
        self._secret = b""

    def for_day(self, day: date) -> bytes:
        if self._day != day:
            self._day = day
            self._secret = secrets.token_bytes(32)
        return self._secret


_private_ip_secret = _DailySecret()


def private_rate_limit_subject(ip: str, *, now: datetime | None = None) -> str:
    """Rate-limit subject for an encrypted request: HMAC-SHA256(daily rotating process secret, ip), never the raw IP."""
    secret = _private_ip_secret.for_day((now or datetime.now(UTC)).date())
    return "iph:" + hmac.new(secret, ip.encode("utf-8"), hashlib.sha256).hexdigest()


def rate_limit_subject(request: Request) -> str:
    """Per-IP rate-limit subject: the hashed subject of an encrypted request, otherwise `ip:<client_ip>`."""
    hashed = getattr(request.state, PRIVATE_RATE_LIMIT_STATE, None)
    if isinstance(hashed, str):
        return hashed
    return f"ip:{client_ip(request)}"


class PrivateRequestPrivacyMiddleware:
    """kasgate-private-402-v1 logging and IP rules for requests with `X-KasGate-Encrypted: 1`.

    Before anything else runs, the caller IP is replaced by its hashed rate-limit subject and the ASGI `client` is
    cleared, so neither application logs nor the server access log (which reads the same scope) can record it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and raw_headers_encrypted(scope.get("headers", [])):
            subject = private_rate_limit_subject(client_ip(Request(scope)))
            scope.setdefault("state", {})[PRIVATE_RATE_LIMIT_STATE] = subject
            scope["client"] = None
        await self.app(scope, receive, send)


async def enforce_rate_limit(redis: Redis, rule: RateLimit, subject: str) -> None:
    """Count one hit for `subject` in the current window; raise RateLimited (429 + Retry-After) when over the limit.

    INCR, EXPIRE NX and TTL run in one MULTI/EXEC, so the window is armed atomically on the first hit and a
    key can never be left without an expiry. Limits and switches come from `Settings`: with
    `rate_limit_enabled` false Redis is never touched; when Redis is unreachable the request gets 503
    (`rate_limit_fail_closed`, default) or is let through (fail open).
    """
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    limit = int(getattr(settings, rule.limit_setting))
    key = f"{RATE_LIMIT_KEY_PREFIX}{rule.route}:{subject}"
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, rule.window_seconds, nx=True)
            pipe.ttl(key)
            count, _, ttl = await pipe.execute()
    except RedisError as exc:
        if settings.rate_limit_fail_closed:
            logger.error("rate limiter unavailable for %s; rejecting request", rule.route, exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="service temporarily unavailable",
                headers={"Retry-After": "5"},
            ) from exc
        logger.warning("rate limiter unavailable for %s; allowing request", rule.route, exc_info=True)
        return
    if int(count) > limit:
        retry_after = int(ttl) if int(ttl) > 0 else rule.window_seconds
        raise RateLimited(retry_after)


def limit_by_ip(rule: RateLimit) -> Callable[[Request, Redis], Awaitable[None]]:
    """Dependency factory: `Depends(limit_by_ip(RATE_LIMIT_...))` limits each client IP."""

    async def dependency(request: Request, redis: Redis = Depends(get_redis)) -> None:
        await enforce_rate_limit(redis, rule, rate_limit_subject(request))

    return dependency
