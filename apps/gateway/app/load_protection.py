"""Rate limits, load shedding and payment header validation for checkout and paid routes, plus directory caching."""

import inspect
import re
from dataclasses import dataclass
from typing import Any, Final, cast

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import get_settings
from app.deps import get_redis
from app.mpp import MPP_MAX_HEADER_BYTES, MppParseError, is_mpp_authorization_header, parse_mpp_authorization
from app.schemas import MAX_HEADER_BYTES, PaymentSignature, X402ErrorBody
from app.security import RateLimit, RateLimited, enforce_rate_limit, rate_limit_subject
from app.x402_v2 import ExactV2PaymentPayload, decode_header_json

# The SDKs and both supported x402 versions allow headers larger than a typical request header because they can
# carry a complete signed transaction. Keep those existing bounds so valid payments are not rejected.
MAX_X402_HEADER_BYTES: Final = 65_536

INVALID_PAYMENT_HEADER_DETAIL: Final = "Invalid payment header."
DIRECTORY_CACHE_CONTROL: Final = "public, s-maxage=45, stale-while-revalidate=60"
PRIVATE_CACHE_CONTROL: Final = "private, no-store"

_LINK_SESSION: Final = re.compile(r"/v1/pay/links/public/[^/]+/sessions")
_HEADER_ONLY_PATHS: Final = frozenset(
    {"/v1/prepaid/deposits", "/v1/prepaid/fund-and-pay", "/api/l1-webhooks/subscriptions"}
)

_PERSONAL_REQUEST_HEADERS: Final = frozenset(
    {
        b"authorization",
        b"proxy-authorization",
        b"cookie",
        b"x-api-key",
        b"payment-signature",
        b"x-payment",
        b"x-k402-payment",
        b"x-kasgate-prepaid",
        b"x-kasgate-agent-key",
        b"x-kasgate-trial",
        b"x-kasgate-channel-voucher",
        b"x-kasgate-encrypted",
        b"x-kasgate-pos-token",
    }
)


@dataclass(frozen=True)
class _Policy:
    per_ip: RateLimit
    per_route: RateLimit
    concurrency_setting: str


CHECKOUT_POLICY: Final = _Policy(
    RateLimit("checkout", "rl_checkout_per_ip_per_minute", 60),
    RateLimit("checkout", "rl_checkout_per_route_per_minute", 60),
    "checkout_max_inflight",
)
PROXY_POLICY: Final = _Policy(
    RateLimit("proxy", "rl_proxy_per_ip_per_minute", 60),
    RateLimit("proxy", "rl_proxy_per_route_per_minute", 60),
    "proxy_max_inflight",
)


def request_path(scope: Scope) -> str:
    path = str(scope.get("path", ""))
    root = str(scope.get("root_path", ""))
    if root and (path == root or path.startswith(root + "/")):
        path = path[len(root) :]
    return path


def protected_route(method: str, path: str) -> tuple[str, _Policy] | None:
    if path.startswith("/p/") and len(path) > 3:
        # One bucket for every slug, so arbitrary unknown slugs cannot create unbounded Redis keys.
        return "proxy", PROXY_POLICY
    if method == "POST":
        if path == "/v1/pay/sessions":
            return "checkout", CHECKOUT_POLICY
        if _LINK_SESSION.fullmatch(path):
            return "checkout_link", CHECKOUT_POLICY
        if path == "/v1/pos/charges":
            return "checkout_pos", CHECKOUT_POLICY
    return None


def _is_preflight(scope: Scope) -> bool:
    if scope.get("method") != "OPTIONS":
        return False
    names = {name.lower() for name, _ in scope.get("headers", [])}
    return b"origin" in names and b"access-control-request-method" in names


def _valid_x402(value: str, *, verify_schema: bool) -> bool:
    data = decode_header_json(value, MAX_X402_HEADER_BYTES)
    if not isinstance(data, dict):
        return False
    if not verify_schema:
        return True
    if "accepted" in data or "payload" in data:
        ExactV2PaymentPayload.model_validate(data)
        return True
    if len(value) > MAX_HEADER_BYTES:
        return False
    PaymentSignature.from_header(value)
    return True


def has_invalid_payment_header(scope: Scope) -> bool:
    # X-PAYMENT is an alias for PAYMENT-SIGNATURE on proxy routes only.
    proxy_alias = request_path(scope).startswith("/p/") and len(request_path(scope)) > 3
    if proxy_alias:
        names = {name.lower() for name, _ in scope.get("headers", [])}
        if b"payment-signature" in names and b"x-payment" in names:
            return True
    for raw_name, raw_value in scope.get("headers", []):
        name = raw_name.lower()
        if name not in (b"payment-signature", b"x-payment", b"authorization"):
            continue
        value = raw_value.decode("latin-1")
        try:
            if name == b"authorization":
                bare = value.strip().lower() == "payment"
                if not bare and not is_mpp_authorization_header(value):
                    continue
                if len(raw_value) > MPP_MAX_HEADER_BYTES or bare:
                    return True
                parse_mpp_authorization(value)
            else:
                # An empty PAYMENT-SIGNATURE has always meant an unpaid request on the proxy.
                if name == b"payment-signature" and not value:
                    continue
                if len(raw_value) > MAX_X402_HEADER_BYTES:
                    return True
                verify_schema = name == b"payment-signature" or (proxy_alias and name == b"x-payment")
                if not _valid_x402(value, verify_schema=verify_schema):
                    return True
        except (ValueError, TypeError, RecursionError, MppParseError):
            return True
    return False


def invalid_payment_response() -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"error": "invalid_payment_header", "detail": INVALID_PAYMENT_HEADER_DETAIL},
        headers={"Cache-Control": PRIVATE_CACHE_CONTROL},
    )


def _retry_response(status_code: int, error: str, detail: str, retry_after: int) -> JSONResponse:
    seconds = max(1, int(retry_after))
    return JSONResponse(
        status_code=status_code,
        content={"error": error, "detail": detail, "retry_after": seconds},
        headers={"Retry-After": str(seconds), "Cache-Control": PRIVATE_CACHE_CONTROL},
    )


async def _redis(request: Request) -> Redis:
    application = request.scope.get("app")
    overrides: dict[Any, Any] = getattr(application, "dependency_overrides", {})
    override = overrides.get(get_redis)
    if override is None:
        return get_redis(request)
    result = override(request) if inspect.signature(override).parameters else override()
    if inspect.isawaitable(result):
        result = await result
    return cast(Redis, result)


class LoadProtectionMiddleware:
    """Per-route limits shared through Redis, and a per-process in-flight limit for each route."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.inflight: dict[str, int] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", ""))
        path = request_path(scope)
        matched = protected_route(method, path)
        if matched is None:
            if method == "POST" and path in _HEADER_ONLY_PATHS and has_invalid_payment_header(scope):
                await invalid_payment_response()(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        if _is_preflight(scope):
            await self.app(scope, receive, send)
            return

        route, policy = matched
        settings = get_settings()
        shedding = settings.load_shedding_enabled
        if shedding and self.inflight.get(route, 0) >= int(getattr(settings, policy.concurrency_setting)):
            response = _retry_response(
                503,
                "service_unavailable",
                "Service temporarily unavailable.",
                settings.load_shedding_retry_after_seconds,
            )
            await response(scope, receive, send)
            return

        # No await between the check above and this increment: the event loop cannot interleave another request.
        if shedding:
            self.inflight[route] = self.inflight.get(route, 0) + 1
        try:
            if settings.rate_limit_enabled:
                request = Request(scope)
                try:
                    redis = await _redis(request)
                    ip_rule = RateLimit(f"load_{route}_ip", policy.per_ip.limit_setting, 60)
                    route_rule = RateLimit(f"load_{route}_route", policy.per_route.limit_setting, 60)
                    # A client already over its own limit must not consume the shared route budget.
                    await enforce_rate_limit(redis, ip_rule, rate_limit_subject(request))
                    await enforce_rate_limit(redis, route_rule, "all")
                except RateLimited as exc:
                    await _retry_response(429, "rate_limited", "Too many requests.", exc.retry_after)(
                        scope, receive, send
                    )
                    return
                except HTTPException as exc:
                    if exc.status_code != 503:
                        raise
                    # Preserve the existing limiter outage responses.
                    content: dict[str, Any]
                    if route == "proxy":
                        content = X402ErrorBody(error="service_unavailable", message=str(exc.detail)).model_dump(
                            mode="json"
                        )
                    else:
                        content = {"detail": str(exc.detail)}
                    await JSONResponse(
                        status_code=503,
                        content=content,
                        headers={"Retry-After": "5", "Cache-Control": PRIVATE_CACHE_CONTROL},
                    )(scope, receive, send)
                    return
            if route == "proxy" and has_invalid_payment_header(scope):
                await invalid_payment_response()(scope, receive, send)
                return
            await self.app(scope, receive, send)
        finally:
            if shedding:
                remaining = self.inflight.get(route, 0) - 1
                if remaining > 0:
                    self.inflight[route] = remaining
                else:
                    self.inflight.pop(route, None)


class DirectoryCacheMiddleware:
    """Allow shared caching only for successful anonymous directory responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") not in ("GET", "HEAD")
            or request_path(scope) != "/v1/directory"
        ):
            await self.app(scope, receive, send)
            return
        personal = any(name.lower() in _PERSONAL_REQUEST_HEADERS for name, _ in scope.get("headers", []))

        async def send_cached(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if (
                    message["status"] == 200
                    and not personal
                    and "set-cookie" not in headers
                    and headers.get("cache-control") != "no-store"
                ):
                    headers["Cache-Control"] = DIRECTORY_CACHE_CONTROL
                    # Public discovery CORS answers every origin with Access-Control-Allow-Origin: *.
                    vary = [
                        part.strip()
                        for value in headers.getlist("vary")
                        for part in value.split(",")
                        if part.strip() and part.strip().lower() != "origin"
                    ]
                    if vary:
                        headers["Vary"] = ", ".join(dict.fromkeys(vary))
                    elif "vary" in headers:
                        del headers["vary"]
                else:
                    headers["Cache-Control"] = PRIVATE_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, send_cached)
