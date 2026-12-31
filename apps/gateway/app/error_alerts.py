"""Signed, deduplicated error alerts for store setup, checkout and Pay Links. Never affects a request."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, cast
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI
from redis.exceptions import ResponseError, WatchError
from sqlalchemy import select
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings, get_settings

logger = logging.getLogger("kasgate.error_alerts")

SIGNATURE_HEADER: Final = "X-KasGate-Signature"
DEDUPE_SECONDS: Final = 3600
DAILY_LIMIT: Final = 20
WEBHOOK_TIMEOUT_SECONDS: Final = 2.0
LOOKUP_TIMEOUT_SECONDS: Final = 2.0
MAX_BACKGROUND_TASKS: Final = 100
MAX_CAPTURE_BYTES: Final = 16384
PENDING_TTL_SECONDS: Final = 7 * 24 * 3600

MAINNET: Final = "kaspa:mainnet"
TESTNET: Final = "kaspa:testnet-10"

SKIPPED_CODES: Final = frozenset(
    {
        "invalid_payment_header",
        "malformed_payment_header",
        "invalid_payment_signature",
        "malformed_payment_signature",
        "quote_expired",
        "session_expired",
        "payment_expired",
        "settlement_expired",
        "rate_limited",
        "rate_limit_exceeded",
        "too_many_requests",
    }
)

_RECORD_LUA: Final = """
local count = redis.call('HINCRBY', KEYS[1], 'count', 1)
redis.call('HSETNX', KEYS[1], 'first_seen', ARGV[1])
redis.call('HSET', KEYS[1], 'last_seen', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[5])
if redis.call('EXISTS', KEYS[2]) == 1 then
  return {0}
end
local daily = tonumber(redis.call('GET', KEYS[3]) or '0')
if daily >= tonumber(ARGV[3]) then
  return {0}
end
local first = redis.call('HGET', KEYS[1], 'first_seen')
redis.call('DEL', KEYS[1])
redis.call('SET', KEYS[2], '1', 'EX', ARGV[2])
redis.call('INCR', KEYS[3])
redis.call('EXPIRE', KEYS[3], ARGV[4])
return {1, count, first}
"""


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def flow_for(path: str) -> str | None:
    if _under(path, "/v1/onboarding"):
        return "guided_store_setup"
    if _under(path, "/v1/pay/links"):
        return "pay_links"
    if path == "/v1/pay/config" or _under(path, "/v1/pay/sessions") or _under(path, "/v1/pay/stablecoin"):
        return "checkout"
    return None


def fallback_route(path: str) -> str:
    """A fixed prefix for requests that failed before a route was matched. Never returns the raw path."""
    for prefix in ("/v1/onboarding", "/v1/pay/links", "/v1/pay/sessions", "/v1/pay/stablecoin", "/v1/pay/config"):
        if _under(path, prefix):
            return prefix if path == prefix else prefix + "/{unmatched}"
    return "{unmatched}"


def route_template(scope: Scope, path: str) -> str:
    fastapi_scope = scope.get("fastapi")
    effective = fastapi_scope.get("effective_route_context") if isinstance(fastapi_scope, dict) else None
    template = getattr(effective, "path", None)
    if not isinstance(template, str) or not template:
        template = getattr(scope.get("route"), "path", None)
    if isinstance(template, str) and template:
        # Recent FastAPI versions keep nested router paths relative to their parent router.
        if _under(template, "/pay/stablecoin") and _under(path, "/v1/pay/stablecoin"):
            template = "/v1" + template
        if flow_for(template) is not None:
            return template
    return fallback_route(path)


def _secret(settings: Settings) -> str:
    value = settings.kasgate_alert_webhook_secret
    return value.get_secret_value().strip() if value is not None else ""


def configuration_problem(settings: Settings) -> str | None:
    url = settings.kasgate_alert_webhook_url.strip()
    if not url:
        return None
    if not _secret(settings):
        return "KASGATE_ALERT_WEBHOOK_URL is set but KASGATE_ALERT_WEBHOOK_SECRET is missing; error alerts are disabled"
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        return "KASGATE_ALERT_WEBHOOK_URL is not a valid HTTP(S) URL; error alerts are disabled"
    return None


def alerts_enabled(settings: Settings) -> bool:
    """Alerts need an explicit URL and secret on either supported network."""
    return (
        settings.kaspa_network in (MAINNET, TESTNET)
        and bool(settings.kasgate_alert_webhook_url.strip())
        and bool(_secret(settings))
        and configuration_problem(settings) is None
    )


def sign_payload(secret: str, body: bytes, timestamp: int) -> str:
    digest = hmac.new(secret.encode("utf-8"), str(timestamp).encode("ascii") + b"." + body, hashlib.sha256)
    return f"t={timestamp},v1={digest.hexdigest()}"


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _iso(now: datetime) -> str:
    return now.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _normalize_id(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (str, uuid.UUID, int, bytes)):
        return None
    raw = _text(value).strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return raw


def ignored_merchants(settings: Settings) -> frozenset[str]:
    raw = settings.kasgate_alert_ignore_merchant_ids.strip()
    if not raw:
        return frozenset()
    values: list[Any]
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        values = parsed if isinstance(parsed, list) else raw.split(",")
    else:
        values = raw.split(",")
    return frozenset(v for item in values if (v := _normalize_id(item)) is not None)


def _codes_from_json(data: Any) -> set[str]:
    codes: set[str] = set()
    if isinstance(data, dict):
        for key in ("error", "code", "detail"):
            value = data.get(key)
            if isinstance(value, str):
                codes.add(value)
            elif isinstance(value, dict):
                for nested in ("error", "code"):
                    if isinstance(value.get(nested), str):
                        codes.add(value[nested])
    return codes


def skipped_exception(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(seen) < 8:
        seen.add(id(exc))
        if getattr(exc, "status_code", None) == 429 or type(exc).__name__ == "RateLimited":
            return True
        for attr in ("code", "error", "reason"):
            value = getattr(exc, attr, None)
            if isinstance(value, str) and value in SKIPPED_CODES:
                return True
        if _codes_from_json({"detail": getattr(exc, "detail", None)}) & SKIPPED_CODES:
            return True
        exc = exc.__cause__ if exc.__cause__ is not None else (None if exc.__suppress_context__ else exc.__context__)
    return False


async def _record_without_lua(redis: Any, keys: tuple[str, str, str], occurred: str) -> list[Any]:
    """Equivalent atomic transaction where Redis scripting is unavailable (for example fakeredis)."""
    pending, sent, daily_key = keys
    attempt = 0
    while True:
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(pending, sent, daily_key)
                data = await pipe.hgetall(pending)
                values = {_text(k): _text(v) for k, v in data.items()}
                count = int(values.get("count", "0")) + 1
                first = values.get("first_seen", occurred)
                suppressed = await pipe.exists(sent)
                daily_raw = await pipe.get(daily_key)
                daily = int(daily_raw) if daily_raw is not None else 0
                deliver = not suppressed and daily < DAILY_LIMIT
                pipe.multi()
                if deliver:
                    pipe.delete(pending)
                    pipe.set(sent, "1", ex=DEDUPE_SECONDS)
                    pipe.incr(daily_key)
                    pipe.expire(daily_key, 2 * 24 * 3600)
                else:
                    pipe.hset(pending, mapping={"count": count, "first_seen": first, "last_seen": occurred})
                    pipe.expire(pending, PENDING_TTL_SECONDS)
                await pipe.execute()
                return [1, count, first] if deliver else [0]
            except WatchError:
                attempt += 1
        await asyncio.sleep(0)


def _new_client() -> httpx.AsyncClient:
    from app.security import build_webhook_client

    return build_webhook_client(WEBHOOK_TIMEOUT_SECONDS)


@dataclass
class AlertEvent:
    route: str
    flow: str
    error_type: str
    occurred: datetime
    request_id: str
    params: dict[str, Any] = field(default_factory=dict)
    authorization: str | None = None
    body_merchant: Any = None


class ErrorAlerts:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.tasks: set[asyncio.Task[None]] = set()
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def startup_check(self) -> None:
        try:
            problem = configuration_problem(get_settings())
            if problem:
                logger.warning(problem)
        except Exception as exc:
            logger.warning("error alert configuration check failed (%s)", type(exc).__name__)

    def submit(self, event: AlertEvent, settings: Settings) -> None:
        if len(self.tasks) >= MAX_BACKGROUND_TASKS:
            logger.warning("error alert dropped: too many pending alerts")
            return
        task = asyncio.create_task(self._run(event, settings))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def drain(self) -> None:
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    async def close(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()

    async def _db_lookup(self, statement: Any) -> list[Any]:
        from app.deps import get_sessionmaker

        override = self.app.dependency_overrides.get(get_sessionmaker)
        if override is not None:
            maker = override()
            if asyncio.iscoroutine(maker):
                maker = await maker
        else:
            maker = get_sessionmaker()
        async with maker() as db:
            row = (await db.execute(statement)).first()
        return list(row) if row is not None else []

    async def classify_linked_session(self, event: AlertEvent) -> None:
        """Shared checkout routes also serve sessions opened from a public Pay Link."""
        from app.models import PayOrder, StablecoinSettlement

        if event.flow != "checkout":
            return
        redis = getattr(self.app.state, "redis", None)
        sid = event.params.get("session_id")

        async def lookup() -> list[Any]:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
                    return await self._db_lookup(query)
            return []

        query: Any = None
        if event.route.startswith("/v1/pay/sessions/{session_id}") and isinstance(sid, str):
            if redis is not None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
                        raw = await redis.get(f"kasgate:pay:session:{sid}")
                    if raw is not None:
                        data = json.loads(raw)
                        if isinstance(data, dict) and "pay_link_id" in data:
                            if data["pay_link_id"]:
                                event.flow = "pay_links"
                            return
            if re.fullmatch(r"pay_[0-9a-f]{32}", sid):
                query = select(PayOrder.pay_link_id).where(PayOrder.session_id == sid)
        elif event.route.startswith("/v1/pay/stablecoin/settlements/{settlement_id}"):
            try:
                settlement = uuid.UUID(str(event.params.get("settlement_id")))
            except ValueError:
                return
            query = (
                select(PayOrder.pay_link_id)
                .join(StablecoinSettlement, StablecoinSettlement.pay_order_id == PayOrder.id)
                .where(StablecoinSettlement.id == settlement)
            )
        if query is not None:
            found = await lookup()
            if found and found[0]:
                event.flow = "pay_links"

    async def _run(self, event: AlertEvent, settings: Settings) -> None:
        try:
            ignored = ignored_merchants(settings)
            if ignored:
                merchant = await self.resolve_merchant(event)
                if merchant is not None and merchant in ignored:
                    return

            redis = getattr(self.app.state, "redis", None)
            if redis is None:
                logger.warning("error alert dropped: Redis is unavailable")
                return
            await self.classify_linked_session(event)
            now = self.clock()
            network = settings.kaspa_network
            digest = hashlib.sha256(f"{event.route}\n{event.error_type}".encode()).hexdigest()[:32]
            base = f"kasgate:error_alerts:{{{network}}}"
            day = now.astimezone(UTC).strftime("%Y-%m-%d")
            occurred = _iso(event.occurred)
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
                    keys = (
                        f"{base}:pending:{digest}",
                        f"{base}:sent:{digest}",
                        f"{base}:daily:{day}",
                    )
                    try:
                        result = await cast(
                            Awaitable[Any],
                            redis.eval(
                                _RECORD_LUA,
                                3,
                                *keys,
                                occurred,
                                DEDUPE_SECONDS,
                                DAILY_LIMIT,
                                2 * 24 * 3600,
                                PENDING_TTL_SECONDS,
                            ),
                        )
                    except ResponseError as exc:
                        if "unknown command" not in str(exc).lower():
                            raise
                        result = await _record_without_lua(redis, keys, occurred)
            except Exception as exc:
                logger.warning("error alert dropped: Redis is unavailable (%s)", type(exc).__name__)
                return
            if not result or int(result[0]) != 1:
                return

            payload = {
                "route": event.route,
                "flow": event.flow,
                "error_type": event.error_type,
                "first_seen": _text(result[2]),
                "last_seen": occurred,
                "count": int(result[1]),
                "request_id": event.request_id,
                "network": network,
            }
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sign_payload(_secret(settings), body, int(now.timestamp())),
            }
            async with asyncio.timeout(WEBHOOK_TIMEOUT_SECONDS):
                async with (
                    _new_client() as client,
                    client.stream(
                        "POST",
                        settings.kasgate_alert_webhook_url.strip(),
                        content=body,
                        headers=headers,
                        follow_redirects=False,
                    ) as response,
                ):
                    if not 200 <= response.status_code < 300:
                        logger.warning("error alert webhook returned HTTP %s", response.status_code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Exception messages may contain the webhook URL or customer data; log only the class.
            logger.warning("error alert delivery failed (%s)", type(exc).__name__)

    async def resolve_merchant(self, event: AlertEvent) -> str | None:
        """Best-effort merchant lookup, only used to filter alerts. None of these values enter the payload."""
        from app import security
        from app.deps import get_sessionmaker
        from app.models import Merchant, OnboardingSession, PayLink, PayOrder, StablecoinSettlement

        redis = getattr(self.app.state, "redis", None)
        override = self.app.dependency_overrides.get(get_sessionmaker)
        route = event.route
        params = event.params

        async def db_value(statement: Any) -> str | None:
            if override is not None:
                maker = override()
                if asyncio.iscoroutine(maker):
                    maker = await maker
            else:
                maker = get_sessionmaker()
            async with maker() as db:
                value = (await db.execute(statement)).scalar_one_or_none()
            return _normalize_id(value)

        async def attempt(fn: Callable[[], Awaitable[str | None]]) -> str | None:
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
                    return await fn()
            except Exception:
                return None

        def as_uuid(value: Any) -> uuid.UUID | None:
            try:
                return uuid.UUID(str(value))
            except (ValueError, TypeError, AttributeError):
                return None

        statement: Any = None
        sid = params.get("session_id")
        if route.startswith("/v1/pay/sessions/") and isinstance(sid, str):

            async def checkout_session() -> str | None:
                if redis is None:
                    return None
                raw = await redis.get(f"kasgate:pay:session:{sid}")
                if raw is None:
                    return None
                data = json.loads(raw)
                return _normalize_id(data.get("merchant_id")) if isinstance(data, dict) else None

            found = await attempt(checkout_session)
            if found is not None:
                return found
            statement = select(PayOrder.merchant_id).where(PayOrder.session_id == sid)
        elif route.startswith("/v1/onboarding/sessions/") and sid is not None:
            key = as_uuid(sid)
            if key is not None:
                statement = select(OnboardingSession.merchant_id).where(OnboardingSession.id == key)
        elif route.startswith("/v1/pay/links/public/") and "slug" in params:
            statement = select(PayLink.merchant_id).where(PayLink.slug == str(params["slug"]))
        elif route.startswith("/v1/pay/links/") and "link_id" in params:
            key = as_uuid(params["link_id"])
            if key is not None:
                statement = select(PayLink.merchant_id).where(PayLink.id == key)
        elif route.startswith("/v1/pay/stablecoin/settlements/") and "settlement_id" in params:
            key = as_uuid(params["settlement_id"])
            if key is not None:
                statement = select(StablecoinSettlement.merchant_id).where(StablecoinSettlement.id == key)

        if statement is not None:
            query = statement
            found = await attempt(lambda: db_value(query))
            if found is not None:
                return found

        if event.authorization:
            scheme, _, token = event.authorization.partition(" ")
            token = token.strip()
            if scheme.lower() == "bearer" and token and token.isascii() and len(token) <= 256:
                if token.startswith(security.API_KEY_PREFIX):
                    digest = security.hash_api_key(token)
                    found = await attempt(lambda: db_value(select(Merchant.id).where(Merchant.api_key_hash == digest)))
                    if found is not None:
                        return found
                elif token.startswith(security.SESSION_TOKEN_PREFIX) and redis is not None:

                    async def login_session() -> str | None:
                        return _normalize_id(await redis.get(security.session_key(token)))

                    found = await attempt(login_session)
                    if found is not None:
                        return found

        # Checkout creation also accepts sessions that name a merchant without authenticating.
        if route == "/v1/pay/sessions":
            return _normalize_id(event.body_merchant)
        return None


class ErrorAlertMiddleware:
    def __init__(self, app: ASGIApp, *, alerts: ErrorAlerts) -> None:
        self.app = app
        self.alerts = alerts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            path = str(scope.get("path", ""))
            root = str(scope.get("root_path", ""))
            if root and _under(path, root):
                path = path[len(root) :]
            initial_flow = flow_for(path)
            settings = get_settings() if initial_flow is not None else None
        except Exception:
            settings = None
            initial_flow = None
            path = ""
        if settings is None or initial_flow is None or not alerts_enabled(settings):
            await self.app(scope, receive, send)
            return

        active = settings
        initial = initial_flow
        request_id = uuid.uuid4().hex
        status = 0
        response_body = bytearray()
        request_body = bytearray()
        request_overflow = False
        capture_request = (
            scope.get("method") == "POST"
            and path == "/v1/pay/sessions"
            and bool(active.kasgate_alert_ignore_merchant_ids.strip())
        )
        finished = False

        def finish(exc: Exception | None = None) -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            try:
                if status == 429 or (exc is None and status < 500):
                    return
                if skipped_exception(exc):
                    return
                if response_body:
                    with contextlib.suppress(Exception):
                        if _codes_from_json(json.loads(bytes(response_body))) & SKIPPED_CODES:
                            return
                route = route_template(scope, path)
                flow = flow_for(route) or initial
                endpoint = scope.get("endpoint")
                if getattr(endpoint, "__module__", None) == "app.pay_links":
                    flow = "pay_links"
                if exc is not None:
                    name = type(exc).__name__
                    error_type = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name) else "Exception"
                else:
                    error_type = f"http_5xx_{status}"
                authorization = None
                body_merchant = None
                if active.kasgate_alert_ignore_merchant_ids.strip():
                    for key, value in scope.get("headers", []):
                        if key.lower() == b"authorization":
                            authorization = value.decode("latin-1")
                            break
                    if capture_request and request_body and not request_overflow:
                        with contextlib.suppress(Exception):
                            data = json.loads(bytes(request_body))
                            if isinstance(data, dict):
                                body_merchant = _normalize_id(data.get("merchant_id"))
                event = AlertEvent(
                    route=route,
                    flow=flow,
                    error_type=error_type,
                    occurred=self.alerts.clock(),
                    request_id=request_id,
                    params=dict(scope.get("path_params") or {}),
                    authorization=authorization,
                    body_merchant=body_merchant,
                )
                self.alerts.submit(event, active)
            except Exception as error:
                logger.warning("error alert could not be scheduled (%s)", type(error).__name__)

        async def receive_capture() -> Message:
            nonlocal request_overflow
            message = await receive()
            if capture_request and message["type"] == "http.request" and not request_overflow:
                chunk = message.get("body", b"")
                if len(request_body) + len(chunk) > MAX_CAPTURE_BYTES:
                    request_overflow = True
                    request_body.clear()
                else:
                    request_body.extend(chunk)
            return message

        async def send_capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            elif message["type"] == "http.response.body" and status >= 500:
                chunk = message.get("body", b"")
                if len(response_body) < MAX_CAPTURE_BYTES:
                    response_body.extend(chunk[: MAX_CAPTURE_BYTES - len(response_body)])
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False) and status >= 400:
                finish()

        try:
            await self.app(scope, receive_capture if capture_request else receive, send_capture)
        except Exception as exc:
            finish(exc)
            raise
        else:
            if not finished and status >= 500:
                finish()


def install_error_alerts(app: FastAPI) -> None:
    alerts = ErrorAlerts(app)
    app.state.error_alerts = alerts
    app.add_middleware(ErrorAlertMiddleware, alerts=alerts)
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: Any) -> AsyncIterator[Any]:
        alerts.startup_check()
        try:
            async with original(application) as state:
                try:
                    yield state
                finally:
                    await alerts.close()
        finally:
            await alerts.close()

    app.router.lifespan_context = lifespan
