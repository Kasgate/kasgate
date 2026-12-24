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
import json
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
from fastapi.responses import JSONResponse, Response
from pydantic import (
    AfterValidator,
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

from gatekeeper.alerts import AlertDispatcher, AlertTarget, WebhookUrlRejected
from gatekeeper.audit_log import ReceiptNotFoundError, SettlementConflictError, SQLiteAuditLog, valid_settlement_id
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
from gatekeeper.circuit_breaker import BreakerConfig, KillSwitchError, KillSwitchRegistry
from gatekeeper.config import ConfigError, has_network_address_prefix, load_settings, validate_network
from gatekeeper.covenants import (
    BatchCloseRequest,
    CloseSettlementResult,
    CoopCloseRequest,
    CovenantError,
    CovenantMetricsSnapshot,
    CovenantVaultManager,
    RefundRequest,
    StreamingVaultRecord,
    VaultOpenRequest,
)
from gatekeeper.disputes import MIN_SIGNING_SECRET_CHARS, verify_dispute_bundle
from gatekeeper.escrow import EscrowError, EscrowManager, valid_dispute_id, valid_escrow_id
from gatekeeper.health_feed import HealthFeedStore, PublicHealthFeed
from gatekeeper.policy import PolicyError, RouteRejected, canonical_origin, load_policy_file, load_policy_from_env
from gatekeeper.policy_engine import EvaluationRequest, LedgerError, PolicyEngine, ReservationNotFoundError
from gatekeeper.price_pinning import (
    InvalidPricePinError,
    PriceDriftExceededError,
    parse_price_pin_headers,
)
from gatekeeper.response_auditor import MAX_BODY_BYTES, ResponseAuditInput, ResponseAuditPolicy
from gatekeeper.session_keys import SessionKeyError, SessionKeyStore
from gatekeeper.v2_store import (
    SQLiteDatabase,
    SQLiteEscrowStore,
    SQLiteSessionKeyStore,
    SQLiteSpendLedger,
    StoreError,
)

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
NetworkName = Literal["kaspa:testnet-10", "kaspa:mainnet"]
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
_MAINNET_ADDRESS_RE = re.compile(r"^kaspa:[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$")
_ADDRESS_RE_BY_NETWORK: Final[dict[str, re.Pattern[str]]] = {
    "kaspa:testnet-10": _KASPATEST_RE,
    "kaspa:mainnet": _MAINNET_ADDRESS_RE,
}
_TX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_RE = _TX_ID_RE
_BAD_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\#]")

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
PaymentMode = Literal["covenant_streaming_vault", "covenant_compute_voucher", "channel_voucher", "prepaid", "on_chain"]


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
    policy_path: Path | None = Field(default=None, alias="GATEKEEPER_POLICY_PATH")
    v2_db_path: Path | None = Field(default=None, alias="GATEKEEPER_V2_DB_PATH")
    dispute_signing_secret: SecretStr | None = Field(default=None, alias="GATEKEEPER_DISPUTE_SIGNING_SECRET")
    alert_webhook_url: str | None = Field(default=None, alias="GATEKEEPER_ALERT_WEBHOOK_URL")
    alert_webhook_secret: SecretStr | None = Field(default=None, alias="GATEKEEPER_ALERT_WEBHOOK_SECRET")
    alert_telegram_bot_token: SecretStr | None = Field(default=None, alias="GATEKEEPER_ALERT_TELEGRAM_BOT_TOKEN")
    alert_telegram_chat_id: str | None = Field(default=None, alias="GATEKEEPER_ALERT_TELEGRAM_CHAT_ID")
    alert_slack_webhook_url: str | None = Field(default=None, alias="GATEKEEPER_ALERT_SLACK_WEBHOOK_URL")
    breaker_max_consecutive_5xx: int | None = Field(default=None, ge=1, alias="GATEKEEPER_BREAKER_MAX_CONSECUTIVE_5XX")
    breaker_denial_burst_threshold: int | None = Field(
        default=None, ge=1, alias="GATEKEEPER_BREAKER_DENIAL_BURST_THRESHOLD"
    )
    breaker_denial_burst_window_sec: float = Field(
        default=60.0, gt=0, le=86_400, alias="GATEKEEPER_BREAKER_DENIAL_BURST_WINDOW_SEC"
    )
    breaker_price_spike_streak_threshold: int | None = Field(
        default=None, ge=1, alias="GATEKEEPER_BREAKER_PRICE_SPIKE_STREAK_THRESHOLD"
    )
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
    network: NetworkName = NETWORK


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
    prefer_vault: StrictBool = False
    vault_id: StrictStr | None = None
    session_cap_sompi: Annotated[StrictInt, Field(gt=0)] | None = None
    expected_price_sompi: Annotated[StrictInt, Field(gt=0)] | None = None
    max_drift_bps: Annotated[StrictInt, Field(ge=0, le=100_000)] | None = None
    max_price_sompi: Annotated[StrictInt, Field(gt=0)] | None = None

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
    covenant_vault_id: StrictStr | None = None
    covenant_sequence: Annotated[StrictInt, Field(ge=1)] | None = None
    covenant_cumulative_settled_sompi: Annotated[StrictInt, Field(ge=0)] | None = None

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
    v2_db: SQLiteDatabase | None = None
    alerts: AlertDispatcher | None = None
    kill_switches: KillSwitchRegistry | None = None
    escrow: EscrowManager | None = None
    covenant_manager: CovenantVaultManager | None = None
    network: str = NETWORK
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
            raise ApiError(404, "not_found", "resource not found on the configured kaspa network") from exc
        if "ConfigError" in names or isinstance(exc, ValueError):
            raise ApiError(422, "invalid_request", "request rejected by the L1 client") from exc
        if isinstance(exc, TimeoutError):
            raise ApiError(504, "l1_timeout", "kaspa REST API timed out") from exc
        logger.warning("L1 call failed: %s", type(exc).__name__)
        raise ApiError(502, "l1_unavailable", "kaspa REST API request failed") from exc
    return result.model_dump(mode="json")


def _require_l1(state: GateKeeperState) -> L1ClientProtocol:
    if state.l1_client is None:
        raise ApiError(503, "l1_unavailable", "no L1 client is configured")
    return state.l1_client


def _check_address(address: str, network: str = NETWORK) -> str:
    normalized = address.strip().lower()
    if network == "kaspa:testnet-10" and normalized.startswith("kaspa:"):
        raise ApiError(422, "mainnet_address_forbidden", "GateKeeper is testnet-10 only; use a kaspatest: address")
    if network == "kaspa:mainnet" and normalized.startswith("kaspatest:"):
        raise ApiError(422, "testnet_address_forbidden", "GateKeeper is on kaspa:mainnet; use a kaspa: address")
    if not _ADDRESS_RE_BY_NETWORK[network].fullmatch(normalized):
        prefix = "kaspa:" if network == "kaspa:mainnet" else "kaspatest:"
        raise ApiError(422, "invalid_address", f"address must be a {prefix} address")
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


def _resolve_network(network: str | None) -> str:
    """Explicit network wins; otherwise the validated KASPA_NETWORK setting (testnet-10 by default, fail-closed)."""
    if network is not None:
        return validate_network(network)
    try:
        return load_settings().kaspa_network
    except Exception as exc:
        raise ConfigError("invalid GateKeeper network configuration; refusing to start") from exc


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


def _breaker_config(cfg: GateKeeperApiSettings) -> BreakerConfig:
    return BreakerConfig(
        max_consecutive_5xx=cfg.breaker_max_consecutive_5xx,
        denial_burst_threshold=cfg.breaker_denial_burst_threshold,
        denial_burst_window_sec=cfg.breaker_denial_burst_window_sec,
        price_spike_streak_threshold=cfg.breaker_price_spike_streak_threshold,
    )


def _alert_dispatcher(cfg: GateKeeperApiSettings) -> AlertDispatcher | None:
    """Build the alert dispatcher from optional env config; invalid (SSRF) targets are dropped, never fatal."""
    targets: list[AlertTarget] = []
    if cfg.alert_webhook_url:
        secret = cfg.alert_webhook_secret.get_secret_value() if cfg.alert_webhook_secret is not None else None
        targets.append(AlertTarget("webhook", cfg.alert_webhook_url, secret=secret or None))
    if cfg.alert_telegram_bot_token is not None and cfg.alert_telegram_chat_id:
        token = cfg.alert_telegram_bot_token.get_secret_value()
        targets.append(
            AlertTarget(
                "telegram", f"https://api.telegram.org/bot{token}/sendMessage", chat_id=cfg.alert_telegram_chat_id
            )
        )
    if cfg.alert_slack_webhook_url:
        targets.append(AlertTarget("slack", cfg.alert_slack_webhook_url))
    safe: list[AlertTarget] = []
    for target in targets:
        try:
            safe.append(target)
            AlertDispatcher([target])
        except (WebhookUrlRejected, ValueError):
            safe.pop()
            logger.error(
                "alert target of kind %s rejected by SSRF/format validation; alerts to it are disabled", target.kind
            )
    return AlertDispatcher(safe) if safe else None


def _dispute_secret(cfg: GateKeeperApiSettings) -> tuple[str | None, bool]:
    secret = cfg.dispute_signing_secret.get_secret_value() if cfg.dispute_signing_secret is not None else None
    if secret is not None and len(secret) < MIN_SIGNING_SECRET_CHARS:
        logger.error(
            "GATEKEEPER_DISPUTE_SIGNING_SECRET is set but shorter than %d characters; v2 fails closed",
            MIN_SIGNING_SECRET_CHARS,
        )
        return None, False
    return secret, True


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
    covenant_manager: CovenantVaultManager | None = None,
    network: str | None = None,
) -> FastAPI:
    """Build the GateKeeper app. Injected collaborators win; auto_wire fills gaps from PR 1 at startup."""
    cfg = settings or GateKeeperApiSettings()
    active_network = _resolve_network(network)
    run_canary = cfg.canary_enabled if canary_enabled is None else canary_enabled
    state = GateKeeperState(
        settings=cfg,
        store=health_store or HealthFeedStore(cfg.data_dir, clock=clock, network=active_network),
        l1_client=l1_client,
        router=router,
        spend_guard=spend_guard,
        policy_engine=policy_engine,
        session_keys=session_keys,
        covenant_manager=covenant_manager,
    )
    state.network = active_network
    if state.policy_engine is None:
        try:
            loaded_policy = load_policy_file(cfg.policy_path) if cfg.policy_path is not None else load_policy_from_env()
        except PolicyError:
            # Fail closed: v2 endpoints deny every evaluation until a valid policy is loaded.
            loaded_policy = None
            state.policy_error = "policy_invalid"
            logger.error("GATEKEEPER_POLICY_PATH is set but the policy manifest is invalid; v2 policy fails closed")
        if loaded_policy is not None:
            db: SQLiteDatabase | None = None
            if cfg.v2_db_path is not None:
                try:
                    db = SQLiteDatabase(cfg.v2_db_path)
                except StoreError:
                    state.policy_error = "v2_store_unavailable"
                    logger.error("GATEKEEPER_V2_DB_PATH is set but the v2 store is unavailable; v2 fails closed")
            if state.policy_error is None:
                state.v2_db = db
                keys = session_keys
                if keys is None:
                    keys = SessionKeyStore(backend=SQLiteSessionKeyStore(db) if db is not None else None)
                state.kill_switches = KillSwitchRegistry(db=db, config=_breaker_config(cfg))
                state.alerts = _alert_dispatcher(cfg)
                state.policy_engine = PolicyEngine(
                    loaded_policy,
                    ledger=SQLiteSpendLedger(db) if db is not None else None,
                    session_keys=keys,
                    audit_log=SQLiteAuditLog(db) if db is not None else None,
                    kill_switches=state.kill_switches,
                    alerts=state.alerts,
                )
                secret, secret_ok = _dispute_secret(cfg)
                if not secret_ok:
                    state.policy_error = "dispute_signing_secret_invalid"
                try:
                    state.escrow = EscrowManager(
                        policy_hash=loaded_policy.policy_hash,
                        session_keys=keys,
                        kill_switches=state.kill_switches,
                        alerts=state.alerts,
                        backend=SQLiteEscrowStore(db) if db is not None else None,
                        signing_secret=secret,
                        policy_engine=state.policy_engine,
                        network=active_network,
                    )
                except LedgerError:
                    state.policy_error = "v2_store_unavailable"
                    logger.error("escrow/dispute records in the v2 store are unreadable; v2 fails closed")
    if state.policy_engine is not None and state.session_keys is None:
        state.session_keys = state.policy_engine.session_keys
    if state.session_keys is None:
        state.session_keys = session_keys or SessionKeyStore()
    if state.kill_switches is None and state.policy_engine is not None:
        state.kill_switches = state.policy_engine.kill_switches
    if state.escrow is None and state.policy_engine is not None and state.kill_switches is not None:
        # Engine injected by the caller: share its session keys, kill switches and alert dispatcher.
        state.escrow = EscrowManager(
            policy_hash=state.policy_engine.policy_hash,
            session_keys=state.policy_engine.session_keys,
            kill_switches=state.kill_switches,
            alerts=state.policy_engine.alerts,
            signing_secret=_dispute_secret(cfg)[0],
            policy_engine=state.policy_engine,
            network=active_network,
        )
        if not _dispute_secret(cfg)[1]:
            state.policy_error = "dispute_signing_secret_invalid"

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
            network=active_network,
        )
        if run_canary:
            state.runner.start()
        if state.alerts is not None:
            state.alerts.start()
        try:
            yield
        finally:
            if state.alerts is not None:
                await state.alerts.stop()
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
        description="GateKeeper paid 402 API on Kaspa (served behind the KasGate gateway).",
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
        return HealthzBody(network=cast(NetworkName, state.network))

    @application.get(f"{API_PREFIX}/covenants/metrics", tags=["free"])
    async def covenant_metrics(st: StateDep) -> CovenantMetricsSnapshot:
        if st.covenant_manager is None:
            return CovenantMetricsSnapshot(
                open_vaults=0,
                accepted_vouchers=0,
                cooperative_closes=0,
                batch_closes=0,
                refunds=0,
                failed_preflight_checks=0,
                total_settled_sompi=0,
            )
        return st.covenant_manager.metrics()

    @application.get(f"{API_PREFIX}/covenants/metrics.prom", tags=["free"])
    async def covenant_metrics_prom(st: StateDep) -> Response:
        if st.covenant_manager is None:
            empty = (
                "gatekeeper_covenant_open_vaults 0\n"
                "gatekeeper_covenant_accepted_vouchers 0\n"
                "gatekeeper_covenant_cooperative_closes 0\n"
                "gatekeeper_covenant_batch_closes 0\n"
                "gatekeeper_covenant_refunds 0\n"
                "gatekeeper_covenant_failed_preflight_checks 0\n"
                "gatekeeper_covenant_total_settled_sompi 0\n"
            )
            return Response(content=empty, media_type="text/plain; version=0.0.4; charset=utf-8")
        return Response(
            content=st.covenant_manager.metrics_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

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
        return await _call_l1(client.get_address_summary(_check_address(address, st.network)))

    @paid.get("/l1/tx/{tx_id}", responses=error_responses)
    async def l1_tx(tx_id: str, st: StateDep) -> dict[str, Any]:
        client = _require_l1(st)
        return await _call_l1(client.get_tx_summary(_check_tx_id(tx_id)))

    @paid.post("/route", response_model=RouteResponse, responses=error_responses)
    async def route(request: Request, body: RouteRequest, st: StateDep) -> RouteResponse | JSONResponse:
        if st.router is None:
            raise ApiError(503, "router_unavailable", "no router is wired into this GateKeeper yet")
        try:
            header_pin = parse_price_pin_headers(request.headers)
        except InvalidPricePinError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_price_pin", "code": "invalid_price_pin", "message": exc.message},
            )
        effective_body = body
        if header_pin is not None:
            updates: dict[str, Any] = {}
            if body.expected_price_sompi is None and header_pin.expected_price_sompi is not None:
                updates["expected_price_sompi"] = header_pin.expected_price_sompi
            if body.max_drift_bps is None and header_pin.expected_price_sompi is not None:
                updates["max_drift_bps"] = header_pin.max_drift_bps
            if body.max_price_sompi is None and header_pin.max_price_sompi is not None:
                updates["max_price_sompi"] = header_pin.max_price_sompi
            if updates:
                effective_body = body.model_copy(update=updates)
        try:
            result = await st.router.route(effective_body)
        except InvalidPricePinError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_price_pin", "code": "invalid_price_pin", "message": exc.message},
            )
        except PriceDriftExceededError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "price_drift_exceeded",
                    "code": "price_drift_exceeded",
                    "message": str(exc),
                    "quoted_price_sompi": exc.quoted_price_sompi,
                    "expected_price_sompi": exc.expected_price_sompi,
                    "max_allowed_price_sompi": exc.max_allowed_price_sompi,
                },
            )
        except Exception as exc:
            raise _route_error(exc) from exc
        raw = result.model_dump() if isinstance(result, BaseModel) else dict(result)
        try:
            return RouteResponse.model_validate(raw)
        except ValidationError as exc:
            logger.error("router returned an invalid result")
            raise ApiError(502, "router_invalid_result", "router returned an invalid result") from exc

    def _require_covenants(st: GateKeeperState) -> CovenantVaultManager:
        if st.covenant_manager is None:
            raise ApiError(503, "covenants_unavailable", "no covenant manager is wired into this GateKeeper")
        return st.covenant_manager

    @paid.post("/covenants/vaults", responses=error_responses)
    async def covenant_vault_open(body: VaultOpenRequest, st: StateDep) -> StreamingVaultRecord:
        mgr = _require_covenants(st)
        try:
            return mgr.open_vault(body)
        except CovenantError as exc:
            status = 409 if exc.code in {"vault_exists", "duplicate_covenant_id", "duplicate_vault_utxo"} else 422
            raise ApiError(status, exc.code, exc.message) from exc

    @paid.get("/covenants/vaults/{vault_id}", responses=error_responses)
    async def covenant_vault_get(vault_id: str, st: StateDep) -> StreamingVaultRecord:
        mgr = _require_covenants(st)
        try:
            return mgr.get_vault(vault_id)
        except CovenantError as exc:
            raise ApiError(404, exc.code, exc.message) from exc

    @paid.post("/covenants/vaults/{vault_id}/coop-close", responses=error_responses)
    async def covenant_vault_coop_close(vault_id: str, body: CoopCloseRequest, st: StateDep) -> CloseSettlementResult:
        mgr = _require_covenants(st)
        try:
            return await mgr.coop_close(vault_id, body)
        except CovenantError as exc:
            status = 404 if exc.code == "vault_not_found" else 409 if exc.code == "vault_not_open" else 422
            raise ApiError(status, exc.code, exc.message) from exc

    @paid.post("/covenants/vaults/{vault_id}/batch-close", responses=error_responses)
    async def covenant_vault_batch_close(vault_id: str, body: BatchCloseRequest, st: StateDep) -> CloseSettlementResult:
        mgr = _require_covenants(st)
        try:
            return await mgr.batch_close(vault_id, body)
        except CovenantError as exc:
            status = 404 if exc.code == "vault_not_found" else 409 if exc.code == "vault_not_open" else 422
            raise ApiError(status, exc.code, exc.message) from exc

    @paid.post("/covenants/vaults/{vault_id}/refund", responses=error_responses)
    async def covenant_vault_refund(vault_id: str, body: RefundRequest, st: StateDep) -> CloseSettlementResult:
        mgr = _require_covenants(st)
        try:
            return await mgr.refund(vault_id, body)
        except CovenantError as exc:
            status = 404 if exc.code == "vault_not_found" else 409 if exc.code == "vault_not_open" else 422
            raise ApiError(status, exc.code, exc.message) from exc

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
    agent_id: Annotated[StrictStr, Field(max_length=128)] | None = None
    reserve: StrictBool = False


class SessionKeyIssueBody(BaseModel):
    """Body of POST /v2/session-keys."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    ttl_seconds: Annotated[StrictInt, Field(ge=1, le=30 * 86_400)]
    max_cumulative_sompi: Annotated[StrictInt, Field(ge=0)]
    allowed_origins: Annotated[list[StrictStr], Field(max_length=100)] = []
    allowed_merchants: Annotated[list[StrictStr], Field(max_length=100)] = []


def _settlement_id(value: str | None) -> str | None:
    if value is not None and not valid_settlement_id(value):
        raise ValueError("settlement id must be printable with no surrounding whitespace")
    return value


_SettlementId = Annotated[StrictStr, Field(min_length=1, max_length=256), AfterValidator(_settlement_id)]


class ReservationBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    reservation_id: Annotated[StrictStr, Field(min_length=1, max_length=64)]


class CommitBody(ReservationBody):
    """Body of POST /v2/policy/commit; optional settlement binding."""

    txid: _SettlementId | None = None
    zk_receipt_id: _SettlementId | None = None


class SettlementBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    txid: _SettlementId | None = None
    zk_receipt_id: _SettlementId | None = None


class KillSwitchBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    scope: Literal["global", "agent", "session_key"]
    target_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    reason: Annotated[StrictStr, Field(min_length=1, max_length=256)] = "manual_freeze"


class UnfreezeBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    scope: Literal["global", "agent", "session_key"]
    target_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None


class OutcomeBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    status_code: Annotated[StrictInt, Field(ge=100, le=599)]
    origin: Annotated[StrictStr, Field(max_length=512)] | None = None


class BreakerResetBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["consecutive_5xx", "denial_burst", "price_spike_streak", "dispute_audit_failed"] | None = None
    target: Annotated[StrictStr, Field(max_length=512)] | None = None
    scope: Literal["global", "origin", "agent"] | None = None


class EscrowLockBody(BaseModel):
    """Body of POST /v2/escrow/lock."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    amount_sompi: Annotated[StrictInt, Field(gt=0, le=(1 << 63) - 1)]
    buyer_address: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    merchant_address: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    timeout_seconds: Annotated[StrictInt, Field(ge=1, le=30 * 86_400)]
    audit_policy: ResponseAuditPolicy = ResponseAuditPolicy()
    origin: Annotated[StrictStr, Field(max_length=512)] | None = None
    path: Annotated[StrictStr, Field(max_length=MAX_ROUTE_PATH_CHARS)] = "/"
    merchant_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    session_key_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    expected_usd: Annotated[StrictStr, Field(max_length=32)] | None = None
    kas_usd_price: Annotated[StrictStr, Field(max_length=32)] | None = None
    quoted_at: StrictStr | float | None = None

    @model_validator(mode="after")
    def _identity(self) -> EscrowLockBody:
        if self.session_key_id is None and self.agent_id is None:
            raise ValueError("agent_id or session_key_id is required")
        return self


class ResponseAuditBody(BaseModel):
    """Body of POST /v2/escrow/{escrow_id}/audit-and-release: the observed upstream response."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    status_code: Annotated[StrictInt, Field(ge=100, le=599)] | None = None
    body_text: Annotated[StrictStr, Field(max_length=MAX_BODY_BYTES)] | None = None
    body_base64: Annotated[StrictStr, Field(max_length=2 * MAX_BODY_BYTES)] | None = None
    body_sha256: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    body_length: Annotated[StrictInt, Field(ge=0, le=MAX_BODY_BYTES)] | None = None
    latency_ms: Annotated[StrictInt, Field(ge=0, le=86_400_000)] | None = None
    signature_valid: StrictBool | None = None
    timed_out: StrictBool = False

    @model_validator(mode="after")
    def _one_body(self) -> ResponseAuditBody:
        if self.body_text is not None and self.body_base64 is not None:
            raise ValueError("supply at most one of body_text or body_base64")
        return self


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
        for field_name in ("challenge_recipient", "expected_recipient"):
            recipient = data.get(field_name)
            if recipient is not None and not has_network_address_prefix(recipient, st.network):
                # Fail closed before evaluation: no reservation is created for a cross-network recipient.
                raise ApiError(
                    403,
                    "network_address_mismatch",
                    f"{field_name} does not use the address prefix of the configured network",
                )
        decision = await st.policy_engine.evaluate(EvaluationRequest(**data), reserve=reserve)
        return decision.model_dump(mode="json")

    async def _finish(body: ReservationBody, st: GateKeeperState, action: str) -> dict[str, Any]:
        engine = _engine(st)
        try:
            if action == "committed":
                txid = body.txid if isinstance(body, CommitBody) else None
                zk = body.zk_receipt_id if isinstance(body, CommitBody) else None
                entry = await engine.commit(body.reservation_id, txid=txid, zk_receipt_id=zk)
            else:
                entry = await engine.release(body.reservation_id)
        except ReservationNotFoundError as exc:
            raise ApiError(404, "reservation_not_found", "reservation is unknown or already finalised") from exc
        except SettlementConflictError as exc:
            raise ApiError(409, "settlement_conflict", "receipt is already bound to a different settlement") from exc
        except ValueError as exc:
            raise ApiError(422, "invalid_settlement_id", "txid or zk_receipt_id is invalid") from exc
        except LedgerError as exc:
            raise ApiError(503, "ledger_unavailable", "spend ledger unavailable") from exc
        result: dict[str, Any] = {"reservation_id": entry.reservation_id, "status": entry.status}
        if action == "committed":
            receipt = engine.receipt_for_reservation(entry.reservation_id)
            if receipt is not None:
                result["receipt_id"] = receipt.receipt_id
                result["txid"] = receipt.txid
                result["zk_receipt_id"] = receipt.zk_receipt_id
        return result

    @v2.post("/policy/commit", responses=error_responses_v2)
    async def commit_reservation(body: CommitBody, st: StateDep) -> dict[str, Any]:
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

    # -- Phase 2 (GK-2.2): audit receipts ---

    @v2.get("/audit/receipts", responses=error_responses_v2)
    async def list_receipts(
        st: StateDep,
        agent_id: str | None = None,
        session_key_id: str | None = None,
        decision: Literal["allow", "deny"] | None = None,
        since: float | None = None,
        limit: int = 100,
        format: Literal["json", "jsonl"] = "json",  # noqa: A002
    ) -> Any:
        engine = _engine(st)
        if not 1 <= limit <= 10_000:
            raise ApiError(422, "invalid_limit", "limit must be between 1 and 10000")
        try:
            receipts = engine.audit_log.query(
                agent_id=agent_id, session_key_id=session_key_id, decision=decision, since=since, limit=limit
            )
        except LedgerError as exc:
            raise ApiError(503, "audit_unavailable", "audit log unavailable") from exc
        rows = [r.to_dict() for r in receipts]
        if format == "jsonl":
            body = "".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows)
            return Response(content=body, media_type="application/x-ndjson")
        return {"receipts": rows, "count": len(rows)}

    @v2.post("/audit/receipts/{receipt_id}/settlement", responses=error_responses_v2)
    async def attach_settlement(receipt_id: str, body: SettlementBody, st: StateDep) -> dict[str, Any]:
        engine = _engine(st)
        if body.txid is None and body.zk_receipt_id is None:
            raise ApiError(422, "settlement_required", "txid or zk_receipt_id is required")
        try:
            receipt = engine.attach_settlement(receipt_id, txid=body.txid, zk_receipt_id=body.zk_receipt_id)
        except ReceiptNotFoundError as exc:
            raise ApiError(404, "receipt_not_found", "audit receipt not found") from exc
        except SettlementConflictError as exc:
            raise ApiError(409, "settlement_conflict", "receipt is already bound to a different settlement") from exc
        except ValueError as exc:
            raise ApiError(422, "invalid_settlement_id", "txid or zk_receipt_id is invalid") from exc
        except LedgerError as exc:
            raise ApiError(503, "audit_unavailable", "audit log unavailable") from exc
        return receipt.to_dict()

    # -- Phase 2 (GK-2.2): kill switches and circuit breakers ---

    def _switches(st: GateKeeperState) -> KillSwitchRegistry:
        _engine(st)
        switches = st.kill_switches
        if switches is None:
            raise ApiError(503, "policy_not_configured", "no GateKeeper v2 policy is configured")
        return switches

    @v2.get("/kill-switch/status", responses=error_responses_v2)
    async def kill_switch_status(st: StateDep) -> dict[str, Any]:
        try:
            return _switches(st).status()
        except LedgerError as exc:
            raise ApiError(503, "kill_switch_unavailable", "kill-switch store unavailable") from exc

    @v2.post("/kill-switch/freeze", responses=error_responses_v2)
    async def kill_switch_freeze(body: KillSwitchBody, st: StateDep) -> dict[str, Any]:
        switches = _switches(st)
        try:
            freeze = switches.freeze(body.scope, body.target_id, body.reason)
        except KillSwitchError as exc:
            raise ApiError(422, "invalid_kill_switch", str(exc)) from exc
        except LedgerError as exc:
            raise ApiError(503, "kill_switch_unavailable", "kill-switch store unavailable") from exc
        engine = _engine(st)
        engine.notify("kill_switch_frozen", scope=freeze.scope, target_id=freeze.target_id, reason=freeze.reason)
        return {"frozen": True, **freeze.to_dict()}

    @v2.post("/kill-switch/unfreeze", responses=error_responses_v2)
    async def kill_switch_unfreeze(body: UnfreezeBody, st: StateDep) -> dict[str, Any]:
        switches = _switches(st)
        try:
            removed = switches.unfreeze(body.scope, body.target_id)
        except KillSwitchError as exc:
            raise ApiError(422, "invalid_kill_switch", str(exc)) from exc
        except LedgerError as exc:
            raise ApiError(503, "kill_switch_unavailable", "kill-switch store unavailable") from exc
        return {"frozen": False, "scope": body.scope, "target_id": body.target_id, "was_frozen": removed}

    @v2.post("/circuit-breaker/report-outcome", responses=error_responses_v2)
    async def report_outcome(body: OutcomeBody, st: StateDep) -> dict[str, Any]:
        switches = _switches(st)
        origin: str | None = None
        if body.origin is not None:
            try:
                origin = canonical_origin(body.origin)
            except RouteRejected:
                raise ApiError(422, "invalid_origin", "origin is malformed") from None
        trips = switches.report_upstream_outcome(origin, body.status_code)
        engine = _engine(st)
        for trip in trips:
            engine.notify("circuit_breaker_tripped", kind=trip.kind, target=trip.target, detail=trip.detail)
        return {
            "recorded": True,
            "tripped": [t.to_dict() for t in trips],
            "open": switches.check_open(None, origin) is not None,
        }

    @v2.post("/circuit-breaker/reset", responses=error_responses_v2)
    async def reset_breaker(body: BreakerResetBody, st: StateDep) -> dict[str, Any]:
        switches = _switches(st)
        try:
            count = switches.reset(body.kind, body.target, body.scope)
        except KillSwitchError as exc:
            raise ApiError(422, "invalid_circuit_breaker", str(exc)) from exc
        return {"reset": count}

    # -- Phase 3 (GK-2.3): conditional escrow, response auditing and disputes ---

    def _escrow(st: GateKeeperState) -> EscrowManager:
        _engine(st)
        if st.escrow is None:
            raise ApiError(503, "escrow_unavailable", "escrow manager unavailable")
        return st.escrow

    def _escrow_error(exc: EscrowError) -> ApiError:
        return ApiError(exc.status, exc.code, exc.code.replace("_", " "))

    def _store_down(exc: Exception) -> ApiError:
        return ApiError(503, "escrow_unavailable", "escrow store unavailable")

    def _check_escrow_id(escrow_id: str) -> str:
        if not valid_escrow_id(escrow_id):
            raise ApiError(404, "escrow_not_found", "escrow not found")
        return escrow_id

    def _check_limit(limit: int) -> int:
        if not 1 <= limit <= 10_000:
            raise ApiError(422, "invalid_limit", "limit must be between 1 and 10000")
        return limit

    def _canon_origin_param(origin: str | None) -> str | None:
        if origin is None:
            return None
        try:
            return canonical_origin(origin)
        except RouteRejected:
            raise ApiError(422, "invalid_origin", "origin is malformed") from None

    @v2.post("/escrow/lock", status_code=201, responses=error_responses_v2)
    async def escrow_lock(body: EscrowLockBody, st: StateDep) -> dict[str, Any]:
        mgr = _escrow(st)
        try:
            rec = await mgr.lock(
                amount_sompi=body.amount_sompi,
                buyer_address=body.buyer_address,
                merchant_address=body.merchant_address,
                timeout_seconds=body.timeout_seconds,
                audit_policy=body.audit_policy,
                origin=body.origin,
                path=body.path,
                merchant_id=body.merchant_id,
                session_key_id=body.session_key_id,
                agent_id=body.agent_id,
                kas_usd_price=body.kas_usd_price,
                quoted_at=body.quoted_at,
                expected_usd=body.expected_usd,
            )
        except EscrowError as exc:
            raise _escrow_error(exc) from exc
        except LedgerError as exc:
            raise _store_down(exc) from exc
        return rec.to_dict()

    @v2.get("/escrow", responses=error_responses_v2)
    async def escrow_list(
        st: StateDep,
        state: Literal["locked", "released", "disputed", "refunded"] | None = None,
        agent_id: str | None = None,
        origin: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        mgr = _escrow(st)
        _check_limit(limit)
        canon = _canon_origin_param(origin)
        try:
            rows = await mgr.list_escrows(state=state, agent_id=agent_id, origin=canon, limit=limit)
        except LedgerError as exc:
            raise _store_down(exc) from exc
        return {"escrows": [r.to_dict() for r in rows], "count": len(rows)}

    @v2.get("/escrow/{escrow_id}", responses=error_responses_v2)
    async def escrow_get(escrow_id: str, st: StateDep) -> dict[str, Any]:
        mgr = _escrow(st)
        try:
            rec = await mgr.get(_check_escrow_id(escrow_id))
        except EscrowError as exc:
            raise _escrow_error(exc) from exc
        except LedgerError as exc:
            raise _store_down(exc) from exc
        return rec.to_dict()

    @v2.post("/escrow/{escrow_id}/audit-and-release", responses=error_responses_v2)
    async def escrow_audit_and_release(escrow_id: str, body: ResponseAuditBody, st: StateDep) -> dict[str, Any]:
        mgr = _escrow(st)
        audit_input = ResponseAuditInput(**body.model_dump())
        try:
            rec, result, bundle = await mgr.release_after_audit(_check_escrow_id(escrow_id), audit_input)
        except EscrowError as exc:
            raise _escrow_error(exc) from exc
        except LedgerError as exc:
            raise _store_down(exc) from exc
        return {
            "escrow": rec.to_dict(),
            "audit_result": result.to_dict(),
            "dispute": None if bundle is None else {**bundle.to_dict(), "verified": _verified(st, bundle.to_dict())},
        }

    def _verified(st: GateKeeperState, bundle: dict[str, Any]) -> bool:
        mgr = st.escrow
        return verify_dispute_bundle(bundle, secret=mgr.signing_secret if mgr is not None else None)

    @v2.post("/escrow/{escrow_id}/refund", responses=error_responses_v2)
    async def escrow_refund(escrow_id: str, st: StateDep) -> dict[str, Any]:
        mgr = _escrow(st)
        try:
            rec = await mgr.refund_on_timeout(_check_escrow_id(escrow_id))
        except EscrowError as exc:
            raise _escrow_error(exc) from exc
        except LedgerError as exc:
            raise _store_down(exc) from exc
        return rec.to_dict()

    @v2.get("/disputes", responses=error_responses_v2)
    async def disputes_list(
        st: StateDep, escrow_id: str | None = None, origin: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        mgr = _escrow(st)
        _check_limit(limit)
        canon = _canon_origin_param(origin)
        try:
            rows = await mgr.list_disputes(escrow_id=escrow_id, origin=canon, limit=limit)
        except LedgerError as exc:
            raise _store_down(exc) from exc
        out = [{**b.to_dict(), "verified": _verified(st, b.to_dict())} for b in rows]
        return {"disputes": out, "count": len(out)}

    @v2.get("/disputes/{dispute_id}", responses=error_responses_v2)
    async def disputes_get(dispute_id: str, st: StateDep) -> dict[str, Any]:
        mgr = _escrow(st)
        if not valid_dispute_id(dispute_id):
            raise ApiError(404, "dispute_not_found", "dispute not found")
        try:
            bundle = await mgr.get_dispute(dispute_id)
        except EscrowError as exc:
            raise _escrow_error(exc) from exc
        except LedgerError as exc:
            raise _store_down(exc) from exc
        data = bundle.to_dict()
        return {**data, "verified": _verified(st, data)}

    return v2


app = create_app()
