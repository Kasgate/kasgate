"""GateKeeper HTTP API (testnet-10): free health and OpenAPI routes, paid L1 data and router routes.

Free (no origin token):
    GET  /healthz                       liveness
    GET  /v1/gatekeeper/health          PublicHealthFeed (rolling 24h canary history)
    GET  /v1/gatekeeper/openapi.json    this service's OpenAPI schema

Paid (reached only through the KasGate gateway at /p/gatekeeper/..., which forwards to the protected origin path
/_gatekeeper/ on 127.0.0.1:8403 with the X-GateKeeper-Origin-Token header):
    GET  /v1/gatekeeper/l1/network
    GET  /v1/gatekeeper/l1/fees
    GET  /v1/gatekeeper/l1/address/{address}
    GET  /v1/gatekeeper/l1/tx/{tx_id}
    POST /v1/gatekeeper/route

Origin token (constant-time hmac.compare_digest over UTF-8 bytes):
    GATEKEEPER_ORIGIN_TOKEN set           missing header -> 401 origin_token_missing, wrong -> 403 origin_token_invalid
    unset, GATEKEEPER_REQUIRE_ORIGIN_TOKEN true (default)   every paid route -> 503 origin_token_not_configured
    unset, GATEKEEPER_REQUIRE_ORIGIN_TOKEN false            paid routes open (local development only)

Every route also answers under a leading /_gatekeeper prefix, so nginx may proxy with or without stripping it.

Wiring: create_app accepts an L1 client, a RouterProtocol, a SpendGuard, a HealthFeedStore, a PaidProbe and the
canary flag. With auto_wire (default) and nothing injected, the lifespan builds PR 1's L1DataClient and SpendGuard
when gatekeeper.l1_data / gatekeeper.spend_guard are importable; without them the L1 routes answer 503 and the paid
canary stays off. No router is auto-wired: POST /v1/gatekeeper/route answers 503 router_unavailable until one is.
"""

from __future__ import annotations

import asyncio
import hmac
import importlib
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Protocol, cast, runtime_checkable
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gatekeeper.canary import (
    DEFAULT_CANARY_INTERVAL_SECONDS,
    DEFAULT_PAID_EVERY_CYCLES,
    CanaryConfig,
    CanaryRunner,
    CanaryTarget,
    PaidCanaryTarget,
    PaidProbe,
    SpendGuardProtocol,
    load_spend_guard,
)
from gatekeeper.health_feed import HealthFeedStore, PublicHealthFeed
from gatekeeper.policy import PolicyError, load_policy_from_env
from gatekeeper.policy_engine import EvaluationRequest, LedgerError, PolicyEngine, ReservationNotFoundError
from gatekeeper.session_keys import SessionKeyError, SessionKeyStore

__all__ = [
    "NETWORK",
    "ORIGIN_PATH_PREFIX",
    "ORIGIN_TOKEN_HEADER",
    "CandidateRouterAdapter",
    "GateKeeperApiSettings",
    "GateKeeperState",
    "L1ClientProtocol",
    "RouteRequest",
    "RouteResponse",
    "RouterProtocol",
    "app",
    "create_app",
]

logger = logging.getLogger("gatekeeper.app")

NETWORK: Final = "kaspa:testnet-10"
SERVICE: Final = "kasgate-gatekeeper"
API_PREFIX: Final = "/v1/gatekeeper"
OPENAPI_PATH: Final = f"{API_PREFIX}/openapi.json"
ORIGIN_PATH_PREFIX: Final = "/_gatekeeper"
ORIGIN_TOKEN_HEADER: Final = "X-GateKeeper-Origin-Token"  # noqa: S105 - a header name, not a secret
MIN_ORIGIN_TOKEN_CHARS: Final = 32
DEFAULT_MAX_PER_CALL_SOMPI: Final = 100_000_000
DEFAULT_MAX_DAILY_SOMPI: Final = 1_000_000_000
MAX_PURPOSE_CHARS: Final = 200
MAX_ROUTE_PATH_CHARS: Final = 2048
MAX_ROUTE_BODY_BYTES: Final = 65_536
MAX_REQUEST_BYTES: Final = 131_072

_KASPATEST_RE = re.compile(r"^kaspatest:[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$")
_TX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_RE = _TX_ID_RE
_BAD_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\#]")

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
PaymentMode = Literal["channel_voucher", "prepaid", "on_chain"]


# --------------------------------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------------------------------


class GateKeeperApiSettings(BaseSettings):
    """API and canary settings. Env names shared with PR 1 (GATEKEEPER_DATA_DIR, caps) keep the same meaning."""

    model_config = SettingsConfigDict(
        env_prefix="",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    data_dir: Path = Field(default=Path("data/gatekeeper"), alias="GATEKEEPER_DATA_DIR")
    canary_enabled: bool = Field(default=True, alias="GATEKEEPER_CANARY_ENABLED")
    canary_interval_seconds: int = Field(
        default=DEFAULT_CANARY_INTERVAL_SECONDS, ge=10, le=86_400, alias="CANARY_INTERVAL_SECONDS"
    )
    canary_probe_timeout_seconds: float = Field(default=10.0, gt=0, le=60, alias="GATEKEEPER_CANARY_TIMEOUT_SECONDS")
    canary_targets: list[CanaryTarget] = Field(default_factory=list, alias="GATEKEEPER_CANARY_TARGETS")
    paid_canary_target: PaidCanaryTarget | None = Field(default=None, alias="GATEKEEPER_PAID_CANARY_TARGET")
    paid_canary_every_cycles: int = Field(default=DEFAULT_PAID_EVERY_CYCLES, ge=1, alias="GATEKEEPER_PAID_CANARY_EVERY")
    origin_token: SecretStr | None = Field(default=None, alias="GATEKEEPER_ORIGIN_TOKEN")
    require_origin_token: bool = Field(default=True, alias="GATEKEEPER_REQUIRE_ORIGIN_TOKEN")
    max_per_call_sompi: int = Field(default=DEFAULT_MAX_PER_CALL_SOMPI, gt=0, alias="GATEKEEPER_MAX_PER_CALL_SOMPI")
    max_daily_sompi: int = Field(default=DEFAULT_MAX_DAILY_SOMPI, gt=0, alias="GATEKEEPER_MAX_DAILY_SOMPI")

    @field_validator("origin_token")
    @classmethod
    def _origin_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or value.get_secret_value().strip() == "":
            return None
        raw = value.get_secret_value().strip()
        if len(raw) < MIN_ORIGIN_TOKEN_CHARS:
            raise ValueError(f"GATEKEEPER_ORIGIN_TOKEN must be at least {MIN_ORIGIN_TOKEN_CHARS} characters")
        return SecretStr(raw)

    @model_validator(mode="after")
    def _caps(self) -> GateKeeperApiSettings:
        if self.max_per_call_sompi > self.max_daily_sompi:
            raise ValueError("GATEKEEPER_MAX_PER_CALL_SOMPI cannot exceed GATEKEEPER_MAX_DAILY_SOMPI")
        if self.paid_canary_target is not None and self.paid_canary_target.amount_sompi > self.max_per_call_sompi:
            raise ValueError("paid canary amount_sompi cannot exceed GATEKEEPER_MAX_PER_CALL_SOMPI")
        return self

    def canary_config(self) -> CanaryConfig:
        return CanaryConfig(
            interval_seconds=float(self.canary_interval_seconds),
            probe_timeout_seconds=self.canary_probe_timeout_seconds,
            paid_every_cycles=self.paid_canary_every_cycles,
            targets=tuple(self.canary_targets),
            paid_target=self.paid_canary_target,
        )


# --------------------------------------------------------------------------------------------------------------------
# Models and protocols
# --------------------------------------------------------------------------------------------------------------------


class ErrorBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    error: StrictStr
    message: StrictStr


class HealthzBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    status: Literal["ok"] = "ok"
    service: Literal["kasgate-gatekeeper"] = SERVICE
    network: Literal["kaspa:testnet-10"] = NETWORK


def _validate_request_path(path: str) -> str:
    """Same rules as the router's RouteRequest.path (PR 4): relative, no scheme, host, traversal or control chars."""
    if "://" in path or path.startswith("//") or _BAD_PATH_CHARS.search(path):
        raise ValueError("path must be a relative URL path without scheme or host")
    raw_path, _, query = path.partition("?")
    segments = [segment for segment in raw_path.split("/") if segment]
    for segment in segments:
        decoded = unquote(unquote(segment))
        if decoded in {".", ".."} or "/" in decoded or "\\" in decoded or "\x00" in decoded:
            raise ValueError("path traversal segments are not allowed")
    cleaned = "/".join(segments)
    return f"{cleaned}?{query}" if query else cleaned


class RouteRequest(BaseModel):
    """Body of POST /v1/gatekeeper/route: field for field the router's RouteRequest (PR 4)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    method: HttpMethod = "GET"
    path: Annotated[StrictStr, Field(max_length=MAX_ROUTE_PATH_CHARS)] = ""
    body: StrictStr | None = None
    purpose: Annotated[StrictStr, Field(min_length=1, max_length=MAX_PURPOSE_CHARS)] = "gatekeeper_route"
    max_spend_sompi: Annotated[StrictInt, Field(gt=0)] | None = None

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return _validate_request_path(value.strip())

    @field_validator("body")
    @classmethod
    def _body(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and info.data.get("method") == "GET":
            raise ValueError("a GET request cannot carry a body")
        if value is not None and len(value.encode("utf-8")) > MAX_ROUTE_BODY_BYTES:
            raise ValueError(f"body must be at most {MAX_ROUTE_BODY_BYTES} bytes")
        return value


class RouteResponse(BaseModel):
    """Response of POST /v1/gatekeeper/route: field for field the router's RouteResult (PR 4)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    provider_url: StrictStr
    payment_mode: PaymentMode
    amount_sompi: Annotated[StrictInt, Field(ge=0)]
    latency_ms: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    response_sha256: StrictStr
    data: Any

    @field_validator("provider_url")
    @classmethod
    def _url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("provider_url must be http(s)")
        return value

    @field_validator("response_sha256")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _SHA256_RE.fullmatch(value):
            raise ValueError("response_sha256 must be 64 lowercase hex characters")
        return value


@runtime_checkable
class L1ClientProtocol(Protocol):
    """The slice of gatekeeper.l1_data.L1DataClient (PR 1) the paid L1 routes call; each returns a Pydantic model."""

    async def get_network_status(self) -> BaseModel: ...

    async def get_fee_estimate(self) -> BaseModel: ...

    async def get_address_summary(self, address: str) -> BaseModel: ...

    async def get_tx_summary(self, tx_id: str) -> BaseModel: ...


@runtime_checkable
class RouterProtocol(Protocol):
    """What POST /v1/gatekeeper/route delegates to. Return a RouteResponse, PR 4's RouteResult, or its dict.

    Raise an exception with a str code attribute (PR 4's RouteError) to report a routing failure;
    PR 4's SpendDeniedError maps to 429.
    """

    async def route(self, request: RouteRequest) -> BaseModel | Mapping[str, Any]: ...


class _CandidateRouter(Protocol):
    async def route(self, request: Any, candidates: Sequence[Any]) -> BaseModel: ...


def _router_request_factory() -> Callable[[dict[str, Any]], object]:
    module = importlib.import_module("gatekeeper.router")
    return cast(Callable[[dict[str, Any]], object], module.RouteRequest.model_validate)


class CandidateRouterAdapter:
    """Adapts PR 4's SmartRouter.route(request, candidates) to RouterProtocol.

    candidates supplies the current Candidate list per call (for example from the KasGate directory and the
    canary feed); request_factory defaults to gatekeeper.router.RouteRequest.model_validate.
    """

    def __init__(
        self,
        router: _CandidateRouter,
        candidates: Callable[[], Awaitable[Sequence[object]]],
        *,
        request_factory: Callable[[dict[str, Any]], object] | None = None,
    ) -> None:
        self._router = router
        self._candidates = candidates
        self._factory = request_factory

    async def route(self, request: RouteRequest) -> BaseModel:
        factory = self._factory or _router_request_factory()
        native = factory(request.model_dump())
        return await self._router.route(native, await self._candidates())


# --------------------------------------------------------------------------------------------------------------------
# State, errors, middleware
# --------------------------------------------------------------------------------------------------------------------


@dataclass
class GateKeeperState:
    settings: GateKeeperApiSettings
    store: HealthFeedStore
    l1_client: L1ClientProtocol | None = None
    router: RouterProtocol | None = None
    spend_guard: SpendGuardProtocol | None = None
    runner: CanaryRunner | None = None
    policy_engine: PolicyEngine | None = None
    session_keys: SessionKeyStore | None = None
    policy_error: str | None = None
    owned_closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


async def _api_error_handler(_: Request, exc: Exception) -> JSONResponse:
    err = cast(ApiError, exc)
    headers = {"Cache-Control": "no-store"}
    return JSONResponse(ErrorBody(error=err.code, message=err.message).model_dump(), err.status_code, headers)


async def _validation_error_handler(_: Request, exc: Exception) -> JSONResponse:
    """422 in the contract error shape. The request input, field values and Pydantic detail are never echoed."""
    err = cast(RequestValidationError, exc)
    fields = sorted({".".join(str(part) for part in e.get("loc", ())[1:]) or "body" for e in err.errors()})
    message = "request validation failed"
    if fields:
        message = f"{message} for: {', '.join(fields)[:200]}"
    return JSONResponse(
        ErrorBody(error="validation_error", message=message).model_dump(), 422, {"Cache-Control": "no-store"}
    )


_HTTP_ERROR_CODES: Final = {404: "not_found", 405: "method_not_allowed", 413: "payload_too_large"}


async def _http_error_handler(_: Request, exc: Exception) -> JSONResponse:
    """404 / 405 / 413 and other HTTP errors in the contract error shape (the exception detail is not echoed)."""
    err = cast(StarletteHTTPException, exc)
    code = _HTTP_ERROR_CODES.get(err.status_code, f"http_{err.status_code}")
    headers = {"Cache-Control": "no-store"}
    if err.headers:
        headers.update({k: v for k, v in err.headers.items() if k.lower() != "location"})
    return JSONResponse(ErrorBody(error=code, message=code.replace("_", " ")).model_dump(), err.status_code, headers)


class BodySizeLimitMiddleware:
    """Rejects requests declaring or streaming more than MAX_REQUEST_BYTES with 413, before routing or auth."""

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_REQUEST_BYTES) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def _reject(self, send: Send) -> None:
        body = ErrorBody(error="payload_too_large", message="payload too large").model_dump_json().encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name == b"content-length" and value.isdigit() and int(value) > self._max_bytes:
                await self._reject(send)
                return
        received = 0
        too_large = False
        chunks: list[Message] = []
        while True:
            message = await receive()
            chunks.append(message)
            if message["type"] != "http.request":
                break
            received += len(message.get("body", b""))
            if received > self._max_bytes:
                too_large = True
                break
            if not message.get("more_body", False):
                break
        if too_large:
            await self._reject(send)
            return
        replay = iter(chunks)

        async def replay_receive() -> Message:
            try:
                return next(replay)
            except StopIteration:
                return await receive()

        await self._app(scope, replay_receive, send)


class OriginPrefixMiddleware:
    """Strips a leading /_gatekeeper so routes match whether or not nginx strips the protected origin prefix."""

    def __init__(self, app: ASGIApp, prefix: str = ORIGIN_PATH_PREFIX) -> None:
        self._app = app
        self._prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            path: str = scope.get("path", "")
            if path == self._prefix or path.startswith(self._prefix + "/"):
                stripped = path[len(self._prefix) :] or "/"
                scope = dict(scope)
                scope["path"] = stripped
                scope["raw_path"] = stripped.encode("utf-8")
        await self._app(scope, receive, send)


def _state(request: Request) -> GateKeeperState:
    return cast(GateKeeperState, request.app.state.gatekeeper)


StateDep = Annotated[GateKeeperState, Depends(_state)]


async def require_origin_token(
    state: StateDep,
    token: Annotated[str | None, Header(alias=ORIGIN_TOKEN_HEADER)] = None,
) -> None:
    """Constant-time origin token check for paid routes; fails closed when a token is required but unset."""
    expected = state.settings.origin_token
    if expected is None:
        if state.settings.require_origin_token:
            raise ApiError(503, "origin_token_not_configured", "paid routes are disabled until an origin token is set")
        return
    if token is None or token == "":
        raise ApiError(401, "origin_token_missing", f"{ORIGIN_TOKEN_HEADER} header is required")
    if not hmac.compare_digest(token.encode("utf-8"), expected.get_secret_value().encode("utf-8")):
        raise ApiError(403, "origin_token_invalid", f"{ORIGIN_TOKEN_HEADER} header is invalid")


def _mro_names(exc: BaseException) -> set[str]:
    return {klass.__name__ for klass in type(exc).__mro__}


async def _call_l1(call: Awaitable[BaseModel]) -> dict[str, Any]:
    """Await one L1 client call and map PR 1's errors to HTTP (messages are generic: no upstream text leaks)."""
    try:
        result = await call
    except Exception as exc:
        names = _mro_names(exc)
        if "L1NotFoundError" in names:
            raise ApiError(404, "not_found", "resource not found on kaspa testnet-10") from exc
        if "ConfigError" in names or isinstance(exc, ValueError):
            raise ApiError(422, "invalid_request", "request rejected by the testnet-10 L1 client") from exc
        if isinstance(exc, TimeoutError):
            raise ApiError(504, "l1_timeout", "kaspa testnet-10 REST API timed out") from exc
        logger.warning("L1 call failed: %s", type(exc).__name__)
        raise ApiError(502, "l1_unavailable", "kaspa testnet-10 REST API request failed") from exc
    return result.model_dump(mode="json")


def _require_l1(state: GateKeeperState) -> L1ClientProtocol:
    if state.l1_client is None:
        raise ApiError(503, "l1_unavailable", "no testnet-10 L1 client is configured")
    return state.l1_client


def _check_address(address: str) -> str:
    normalized = address.strip().lower()
    if normalized.startswith("kaspa:"):
        raise ApiError(422, "mainnet_address_forbidden", "GateKeeper is testnet-10 only; use a kaspatest: address")
    if not _KASPATEST_RE.fullmatch(normalized):
        raise ApiError(422, "invalid_address", "address must be a kaspatest: address")
    return normalized


def _check_tx_id(tx_id: str) -> str:
    normalized = tx_id.strip().lower()
    if not _TX_ID_RE.fullmatch(normalized):
        raise ApiError(422, "invalid_tx_id", "tx_id must be 64 hexadecimal characters")
    return normalized


_ROUTE_CODE_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ROUTE_UNAVAILABLE_CODES: Final = frozenset(
    {"no_candidates", "wrong_network", "no_healthy_candidates", "over_cap", "attempts_exhausted", "all_attempts_failed"}
)


def _router_code(exc: Exception) -> str | None:
    """The router's error code, only from a RouteError / SpendDeniedError and only if it matches the code shape."""
    names = _mro_names(exc)
    if not ({"RouteError", "SpendDeniedError"} & names):
        return None
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _ROUTE_CODE_RE.fullmatch(code):
        return code
    return None


def _route_error(exc: Exception) -> ApiError:
    names = _mro_names(exc)
    code = _router_code(exc)
    if "SpendDeniedError" in names:
        return ApiError(429, code or "spend_guard_denied", "spend cap or circuit breaker denied the payment")
    if code is not None:
        status = 503 if code in _ROUTE_UNAVAILABLE_CODES else 502
        return ApiError(status, code, "routing failed")
    if "RouteError" not in names and isinstance(exc, ValueError):
        return ApiError(422, "invalid_route_request", "route request rejected by the router")
    logger.error("router failed: %s", type(exc).__name__)
    return ApiError(502, "router_error", "routing failed")


# --------------------------------------------------------------------------------------------------------------------
# Auto-wiring of PR 1
# --------------------------------------------------------------------------------------------------------------------


def _load_l1_client() -> tuple[L1ClientProtocol, Callable[[], Awaitable[None]]] | None:
    try:
        l1_module = importlib.import_module("gatekeeper.l1_data")
        config_module = importlib.import_module("gatekeeper.config")
    except ImportError:
        logger.info("gatekeeper.l1_data not available; L1 routes answer 503")
        return None
    settings = config_module.load_settings()
    raw_client = l1_module.L1DataClient.from_settings(settings)
    closer = getattr(raw_client, "aclose", None)
    if not isinstance(raw_client, L1ClientProtocol) or not callable(closer):
        raise TypeError("gatekeeper.l1_data.L1DataClient does not implement L1ClientProtocol")
    return raw_client, cast(Callable[[], Awaitable[None]], closer)


# --------------------------------------------------------------------------------------------------------------------
# Factory
# --------------------------------------------------------------------------------------------------------------------


error_responses_v2: dict[int | str, dict[str, Any]] = {code: {"model": ErrorBody} for code in (401, 403, 404, 422, 503)}


def create_app(
    settings: GateKeeperApiSettings | None = None,
    *,
    l1_client: L1ClientProtocol | None = None,
    router: RouterProtocol | None = None,
    spend_guard: SpendGuardProtocol | None = None,
    health_store: HealthFeedStore | None = None,
    paid_probe: PaidProbe | None = None,
    canary_enabled: bool | None = None,
    canary_http_client: httpx.AsyncClient | None = None,
    auto_wire: bool = True,
    clock: Callable[[], datetime] | None = None,
    policy_engine: PolicyEngine | None = None,
    session_keys: SessionKeyStore | None = None,
) -> FastAPI:
    """Build the GateKeeper app. Injected collaborators win; auto_wire fills gaps from PR 1 at startup."""
    cfg = settings or GateKeeperApiSettings()
    run_canary = cfg.canary_enabled if canary_enabled is None else canary_enabled
    state = GateKeeperState(
        settings=cfg,
        store=health_store or HealthFeedStore(cfg.data_dir, clock=clock),
        l1_client=l1_client,
        router=router,
        spend_guard=spend_guard,
        policy_engine=policy_engine,
        session_keys=session_keys,
    )
    if state.policy_engine is None:
        try:
            loaded_policy = load_policy_from_env()
        except PolicyError:
            # Fail closed: v2 endpoints deny every evaluation until a valid policy is loaded.
            loaded_policy = None
            state.policy_error = "policy_invalid"
            logger.error("GATEKEEPER_POLICY_PATH is set but the policy manifest is invalid; v2 policy fails closed")
        if loaded_policy is not None:
            state.policy_engine = PolicyEngine(loaded_policy, session_keys=session_keys)
    if state.policy_engine is not None and state.session_keys is None:
        state.session_keys = state.policy_engine.session_keys
    if state.session_keys is None:
        state.session_keys = session_keys or SessionKeyStore()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if auto_wire and state.l1_client is None:
            loaded = _load_l1_client()
            if loaded is not None:
                state.l1_client, closer = loaded
                state.owned_closers.append(closer)
        if auto_wire and state.spend_guard is None:
            state.spend_guard = load_spend_guard(
                cfg.data_dir, max_per_call_sompi=cfg.max_per_call_sompi, max_daily_sompi=cfg.max_daily_sompi
            )
        state.runner = CanaryRunner(
            state.store,
            cfg.canary_config(),
            http_client=canary_http_client,
            l1_client=state.l1_client,
            spend_guard=state.spend_guard,
            paid_probe=paid_probe,
            clock=clock,
        )
        if run_canary:
            state.runner.start()
        try:
            yield
        finally:
            await state.runner.stop()
            for closer in reversed(state.owned_closers):
                try:
                    await closer()
                except Exception as exc:
                    logger.warning("closing collaborator failed: %s", type(exc).__name__)
            state.owned_closers.clear()

    application = FastAPI(
        title="KasGate GateKeeper",
        version="0.1.0",
        description="GateKeeper paid 402 API on Kaspa testnet-10 (served behind the KasGate gateway).",
        openapi_url=OPENAPI_PATH,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
    )
    application.state.gatekeeper = state
    application.add_exception_handler(ApiError, _api_error_handler)
    application.add_exception_handler(RequestValidationError, _validation_error_handler)
    application.add_exception_handler(StarletteHTTPException, _http_error_handler)
    application.add_middleware(BodySizeLimitMiddleware)
    application.add_middleware(OriginPrefixMiddleware)

    @application.get("/healthz", tags=["free"])
    async def healthz() -> HealthzBody:
        return HealthzBody()

    @application.get(f"{API_PREFIX}/health", tags=["free"])
    async def health(st: StateDep) -> PublicHealthFeed:
        spend_today, daily_cap = 0, st.settings.max_daily_sompi
        guard = st.spend_guard
        if guard is not None:
            try:
                summary = await asyncio.to_thread(guard.get_spend_summary)
                spend_today, daily_cap = summary.today_spent_sompi, summary.max_daily_sompi
            except Exception as exc:
                logger.warning("spend summary unavailable: %s", type(exc).__name__)
        return await asyncio.to_thread(
            partial(
                st.store.build_feed,
                canary_interval_seconds=st.settings.canary_interval_seconds,
                spend_today_sompi=spend_today,
                daily_cap_sompi=daily_cap,
            )
        )

    error_responses: dict[int | str, dict[str, Any]] = {
        code: {"model": ErrorBody} for code in (401, 403, 404, 422, 429, 502, 503, 504)
    }
    paid = APIRouter(prefix=API_PREFIX, tags=["paid"], dependencies=[Depends(require_origin_token)])

    @paid.get("/l1/network", responses=error_responses)
    async def l1_network(st: StateDep) -> dict[str, Any]:
        return await _call_l1(_require_l1(st).get_network_status())

    @paid.get("/l1/fees", responses=error_responses)
    async def l1_fees(st: StateDep) -> dict[str, Any]:
        return await _call_l1(_require_l1(st).get_fee_estimate())

    @paid.get("/l1/address/{address}", responses=error_responses)
    async def l1_address(address: str, st: StateDep) -> dict[str, Any]:
        client = _require_l1(st)
        return await _call_l1(client.get_address_summary(_check_address(address)))

    @paid.get("/l1/tx/{tx_id}", responses=error_responses)
    async def l1_tx(tx_id: str, st: StateDep) -> dict[str, Any]:
        client = _require_l1(st)
        return await _call_l1(client.get_tx_summary(_check_tx_id(tx_id)))

    @paid.post("/route", responses=error_responses)
    async def route(body: RouteRequest, st: StateDep) -> RouteResponse:
        if st.router is None:
            raise ApiError(503, "router_unavailable", "no router is wired into this GateKeeper yet")
        try:
            result = await st.router.route(body)
        except Exception as exc:
            raise _route_error(exc) from exc
        raw = result.model_dump() if isinstance(result, BaseModel) else dict(result)
        try:
            return RouteResponse.model_validate(raw)
        except ValidationError as exc:
            logger.error("router returned an invalid result")
            raise ApiError(502, "router_invalid_result", "router returned an invalid result") from exc

    application.include_router(paid)
    application.include_router(_build_v2_router())
    return application


# --------------------------------------------------------------------------------------------------------------------
# GateKeeper v2 Phase 1 (GK-2.1): policy and scoped session keys
# --------------------------------------------------------------------------------------------------------------------


class PolicyEvaluateBody(BaseModel):
    """Body of POST /v2/policy/evaluate."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    amount_sompi: Annotated[StrictInt, Field(gt=0)]
    origin: StrictStr | None = None
    path: Annotated[StrictStr, Field(max_length=MAX_ROUTE_PATH_CHARS)] = "/"
    merchant_id: Annotated[StrictStr, Field(max_length=128)] | None = None
    challenge_recipient: Annotated[StrictStr, Field(max_length=128)] | None = None
    expected_recipient: Annotated[StrictStr, Field(max_length=128)] | None = None
    catalog_baseline_sompi: Annotated[StrictInt, Field(ge=0)] | None = None
    expected_sompi: Annotated[StrictInt, Field(ge=0)] | None = None
    expected_usd: Annotated[StrictStr, Field(max_length=32)] | None = None
    kas_usd_price: Annotated[StrictStr, Field(max_length=32)] | None = None
    quoted_at: StrictStr | float | None = None
    session_key_id: Annotated[StrictStr, Field(max_length=128)] | None = None
    reserve: StrictBool = False


class SessionKeyIssueBody(BaseModel):
    """Body of POST /v2/session-keys."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    ttl_seconds: Annotated[StrictInt, Field(ge=1, le=30 * 86_400)]
    max_cumulative_sompi: Annotated[StrictInt, Field(ge=0)]
    allowed_origins: Annotated[list[StrictStr], Field(max_length=100)] = []
    allowed_merchants: Annotated[list[StrictStr], Field(max_length=100)] = []


class ReservationBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    reservation_id: Annotated[StrictStr, Field(min_length=1, max_length=64)]


def _build_v2_router() -> APIRouter:
    """All /v2 routes sit behind the same origin-token check as the paid v1 routes."""
    v2 = APIRouter(prefix="/v2", tags=["policy-v2"], dependencies=[Depends(require_origin_token)])

    def _engine(st: GateKeeperState) -> PolicyEngine:
        if st.policy_error is not None:
            raise ApiError(503, "policy_invalid", "the configured policy manifest is invalid; v2 fails closed")
        if st.policy_engine is None:
            raise ApiError(503, "policy_not_configured", "no GateKeeper v2 policy is configured")
        return st.policy_engine

    @v2.get("/policy", responses=error_responses_v2)
    async def get_policy(st: StateDep) -> dict[str, Any]:
        if st.policy_error is not None:
            return {"enabled": False, "error": "policy_invalid"}
        engine = st.policy_engine
        if engine is None:
            return {"enabled": False}
        return {
            "enabled": True,
            "schema_version": engine.policy.schema_version,
            "policy_hash": engine.policy_hash,
            "policy": engine.policy.model_dump(mode="json"),
        }

    @v2.post("/policy/evaluate", responses=error_responses_v2)
    async def evaluate_policy(body: PolicyEvaluateBody, st: StateDep) -> dict[str, Any]:
        if st.policy_error is not None or st.policy_engine is None:
            reason = "policy_invalid" if st.policy_error is not None else "policy_not_configured"
            return {"allowed": False, "reason": reason, "policy_hash": None, "details": {}, "reservation_id": None}
        data = body.model_dump()
        reserve = bool(data.pop("reserve"))
        decision = await st.policy_engine.evaluate(EvaluationRequest(**data), reserve=reserve)
        return decision.model_dump(mode="json")

    async def _finish(body: ReservationBody, st: StateDep, action: str) -> dict[str, Any]:
        engine = _engine(st)
        try:
            entry = await (
                engine.commit(body.reservation_id) if action == "committed" else engine.release(body.reservation_id)
            )
        except ReservationNotFoundError as exc:
            raise ApiError(404, "reservation_not_found", "reservation is unknown or already finalised") from exc
        except LedgerError as exc:
            raise ApiError(503, "ledger_unavailable", "spend ledger unavailable") from exc
        return {"reservation_id": entry.reservation_id, "status": entry.status}

    @v2.post("/policy/commit", responses=error_responses_v2)
    async def commit_reservation(body: ReservationBody, st: StateDep) -> dict[str, Any]:
        return await _finish(body, st, "committed")

    @v2.post("/policy/release", responses=error_responses_v2)
    async def release_reservation(body: ReservationBody, st: StateDep) -> dict[str, Any]:
        return await _finish(body, st, "released")

    @v2.post("/session-keys", status_code=201, responses=error_responses_v2)
    async def issue_session_key(body: SessionKeyIssueBody, st: StateDep) -> dict[str, Any]:
        engine = _engine(st)
        store = st.session_keys or engine.session_keys
        try:
            key = await store.issue(
                policy_hash=engine.policy_hash,
                agent_id=body.agent_id,
                ttl_seconds=body.ttl_seconds,
                max_cumulative_sompi=body.max_cumulative_sompi,
                allowed_origins=body.allowed_origins,
                allowed_merchants=body.allowed_merchants,
            )
        except SessionKeyError as exc:
            raise ApiError(422, "invalid_session_key_request", str(exc)) from exc
        return key.public_dict()

    @v2.get("/session-keys", responses=error_responses_v2)
    async def list_session_keys(st: StateDep) -> dict[str, Any]:
        _engine(st)
        store = st.session_keys
        keys = await store.list_keys() if store is not None else []
        now = store.now() if store is not None else 0.0
        return {"session_keys": [{**k.public_dict(), "expired": now >= k.expires_at} for k in keys]}

    @v2.post("/session-keys/{session_key_id}/revoke", responses=error_responses_v2)
    async def revoke_session_key(session_key_id: str, st: StateDep) -> dict[str, Any]:
        _engine(st)
        store = st.session_keys
        key = await store.revoke(session_key_id) if store is not None else None
        if key is None:
            raise ApiError(404, "session_key_not_found", "session key not found")
        return key.public_dict()

    return v2


app = create_app()
