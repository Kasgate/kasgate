"""GateKeeper PR 2: paid 402 API, 24/7 canary and health feed (offline, testnet-10 only)."""

from __future__ import annotations

import asyncio
import hmac
import importlib
import json
import os
import types
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from gatekeeper.app import (
    ORIGIN_TOKEN_HEADER,
    CandidateRouterAdapter,
    GateKeeperApiSettings,
    RouteRequest,
    RouteResponse,
    create_app,
)
from gatekeeper.canary import (
    CanaryConfig,
    CanaryRunner,
    CanaryTarget,
    PaidCanaryTarget,
    PaidProbeNotSentError,
    PaidProbeOutcome,
    SpendGuardProtocol,
    load_spend_guard,
    validate_target_url,
)
from gatekeeper.health_feed import (
    FEED_FILENAME,
    CanaryCheckResult,
    CanaryRun,
    HealthFeedStore,
    PublicHealthFeed,
    compute_status,
    compute_uptime_pct,
    isoformat_utc,
    parse_iso_utc,
)

TOKEN = "t" * 40
ADDRESS = "kaspatest:" + "q" * 61
TX_ID = "ab" * 32
SHA = "cd" * 32
T0 = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)


# ------------------------------------------------------------------------------------------------------------------
# Fakes
# ------------------------------------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class NetworkStatus(BaseModel):
    network: str = "kaspa:testnet-10"
    is_synced: bool = True
    virtual_daa_score: int = 1
    sampled_at: datetime = T0


class FeeEstimate(BaseModel):
    normal_feerate_sompi_per_mass: float = 1.0
    estimated_tx_fee_sompi: int = 2036


class AddressSummary(BaseModel):
    address: str
    balance_sompi: int = 5
    utxo_count: int = 1


class TxSummary(BaseModel):
    tx_id: str
    accepted: bool = True


class L1DataError(RuntimeError):
    pass


class L1NotFoundError(L1DataError):
    pass


class ConfigError(ValueError):
    pass


@dataclass
class FakeL1:
    synced: bool = True
    error: BaseException | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)

    def _maybe_raise(self) -> None:
        if self.error is not None:
            raise self.error

    async def get_network_status(self) -> NetworkStatus:
        self.calls.append(("network", ""))
        self._maybe_raise()
        return NetworkStatus(is_synced=self.synced)

    async def get_fee_estimate(self) -> FeeEstimate:
        self.calls.append(("fees", ""))
        self._maybe_raise()
        return FeeEstimate()

    async def get_address_summary(self, address: str) -> AddressSummary:
        self.calls.append(("address", address))
        self._maybe_raise()
        return AddressSummary(address=address)

    async def get_tx_summary(self, tx_id: str) -> TxSummary:
        self.calls.append(("tx", tx_id))
        self._maybe_raise()
        return TxSummary(tx_id=tx_id)


class SpendCapExceededError(RuntimeError):
    pass


@dataclass(frozen=True)
class FakeReservation:
    reservation_id: str


@dataclass(frozen=True)
class FakeSummary:
    today_spent_sompi: int
    remaining_daily_sompi: int
    max_daily_sompi: int


@dataclass
class FakeGuard:
    max_daily_sompi: int = 1_000
    max_per_call_sompi: int = 500
    spent: int = 0
    held: dict[str, int] = field(default_factory=dict)
    commits: list[tuple[str, int | None, str | None]] = field(default_factory=list)
    releases: list[str] = field(default_factory=list)
    reserve_calls: int = 0
    reserve_error: BaseException | None = None

    def reserve(self, amount_sompi: int, *, memo: str = "") -> FakeReservation:
        self.reserve_calls += 1
        if self.reserve_error is not None:
            raise self.reserve_error
        if amount_sompi > self.max_per_call_sompi or self.spent + sum(self.held.values()) + amount_sompi > (
            self.max_daily_sompi
        ):
            raise SpendCapExceededError("cap")
        rid = f"r{self.reserve_calls}"
        self.held[rid] = amount_sompi
        return FakeReservation(rid)

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object:
        amount = self.held.pop(reservation_id)
        self.spent += amount if actual_sompi is None else actual_sompi
        self.commits.append((reservation_id, actual_sompi, tx_id))
        return None

    def release(self, reservation_id: str) -> None:
        self.held.pop(reservation_id)
        self.releases.append(reservation_id)

    def get_spend_summary(self) -> FakeSummary:
        used = self.spent + sum(self.held.values())
        return FakeSummary(self.spent, max(0, self.max_daily_sompi - used), self.max_daily_sompi)


class RouteError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SpendDeniedError(RouteError):
    pass


class RouteResultModel(BaseModel):
    provider_url: str
    payment_mode: str
    amount_sompi: int
    latency_ms: float
    response_sha256: str
    data: Any


def route_result(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "provider_url": "https://gw.example/p/x",
        "payment_mode": "channel_voucher",
        "amount_sompi": 40_000_000,
        "latency_ms": 12.5,
        "response_sha256": SHA,
        "data": {"ok": True},
    }
    base.update(overrides)
    return base


@dataclass
class FakeRouter:
    result: BaseModel | Mapping[str, Any] | None = None
    error: Exception | None = None
    requests: list[RouteRequest] = field(default_factory=list)

    async def route(self, request: RouteRequest) -> BaseModel | Mapping[str, Any]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


@dataclass
class FakePaidProbe:
    outcome: PaidProbeOutcome | None = None
    error: BaseException | None = None
    calls: int = 0

    async def __call__(self, target: PaidCanaryTarget) -> PaidProbeOutcome:
        self.calls += 1
        if self.error is not None:
            raise self.error
        assert self.outcome is not None
        return self.outcome


def settings(tmp_path: Path, **overrides: Any) -> GateKeeperApiSettings:
    values: dict[str, Any] = {"GATEKEEPER_DATA_DIR": tmp_path, "GATEKEEPER_ORIGIN_TOKEN": TOKEN}
    values.update(overrides)
    return GateKeeperApiSettings(**values)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def l1() -> FakeL1:
    return FakeL1()


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def router() -> FakeRouter:
    return FakeRouter(result=route_result())


@pytest.fixture
def client(tmp_path: Path, clock: FakeClock, l1: FakeL1, guard: FakeGuard, router: FakeRouter) -> Iterator[TestClient]:
    application = create_app(
        settings(tmp_path),
        l1_client=l1,
        router=router,
        spend_guard=guard,
        canary_enabled=False,
        auto_wire=False,
        clock=clock,
    )
    with TestClient(application) as tc:
        yield tc


AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}


def check(ok: bool = True, *, target: str = "gw", at: datetime = T0, kind: str = "free_http") -> CanaryCheckResult:
    return CanaryCheckResult(
        target=target,
        kind=kind,
        ok=ok,
        latency_ms=1.0,
        status_code=200 if ok else 500,
        payment_mode="free",
        amount_sompi=0,
        checked_at=isoformat_utc(at),
        error=None if ok else "http_500",
    )


# ------------------------------------------------------------------------------------------------------------------
# Free routes and OpenAPI
# ------------------------------------------------------------------------------------------------------------------


def test_healthz(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "kasgate-gatekeeper", "network": "kaspa:testnet-10"}


def test_health_feed_offline_and_schema(client: TestClient, guard: FakeGuard) -> None:
    guard.spent = 250
    response = client.get("/v1/gatekeeper/health")
    assert response.status_code == 200
    feed = PublicHealthFeed.model_validate(response.json())
    assert feed.status == "offline"
    assert feed.network == "kaspa:testnet-10"
    assert feed.canary_interval_seconds == 300
    assert feed.spend_today_sompi == 250
    assert feed.daily_cap_sompi == 1_000
    assert feed.last_24h_runs == 0
    assert feed.uptime_24h_pct == 0.0
    assert feed.checks == []
    assert set(response.json()) == set(PublicHealthFeed.model_fields)


def test_health_feed_free_without_token(client: TestClient) -> None:
    assert client.get("/v1/gatekeeper/health", headers={ORIGIN_TOKEN_HEADER: "wrong"}).status_code == 200


def test_health_feed_without_guard_uses_configured_cap(tmp_path: Path) -> None:
    application = create_app(
        settings(tmp_path, GATEKEEPER_MAX_DAILY_SOMPI=777, GATEKEEPER_MAX_PER_CALL_SOMPI=7),
        canary_enabled=False,
        auto_wire=False,
    )
    with TestClient(application) as tc:
        body = tc.get("/v1/gatekeeper/health").json()
    assert body["spend_today_sompi"] == 0
    assert body["daily_cap_sompi"] == 777


def test_health_feed_survives_spend_summary_error(tmp_path: Path) -> None:
    class BrokenGuard(FakeGuard):
        def get_spend_summary(self) -> FakeSummary:
            raise RuntimeError("db locked")

    application = create_app(settings(tmp_path), spend_guard=BrokenGuard(), canary_enabled=False, auto_wire=False)
    with TestClient(application) as tc:
        response = tc.get("/v1/gatekeeper/health")
    assert response.status_code == 200
    assert response.json()["spend_today_sompi"] == 0


def test_openapi_schema(client: TestClient) -> None:
    response = client.get("/v1/gatekeeper/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    paths = schema["paths"]
    for path in (
        "/healthz",
        "/v1/gatekeeper/health",
        "/v1/gatekeeper/l1/network",
        "/v1/gatekeeper/l1/fees",
        "/v1/gatekeeper/l1/address/{address}",
        "/v1/gatekeeper/l1/tx/{tx_id}",
        "/v1/gatekeeper/route",
    ):
        assert path in paths
    params = paths["/v1/gatekeeper/l1/fees"]["get"]["parameters"]
    assert any(p["name"] == ORIGIN_TOKEN_HEADER and p["in"] == "header" for p in params)
    assert "parameters" not in paths["/v1/gatekeeper/health"]["get"]
    assert "PublicHealthFeed" in schema["components"]["schemas"]
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404


def test_origin_prefix_is_accepted(client: TestClient) -> None:
    assert client.get("/_gatekeeper/healthz").status_code == 200
    assert client.get("/_gatekeeper/v1/gatekeeper/health").status_code == 200
    assert client.get("/_gatekeeper/v1/gatekeeper/l1/fees", headers=AUTH).status_code == 200
    assert client.get("/_gatekeeper/v1/gatekeeper/l1/fees").status_code == 401
    assert client.get("/_gatekeeperx/healthz").status_code == 404


# ------------------------------------------------------------------------------------------------------------------
# Origin token
# ------------------------------------------------------------------------------------------------------------------

PAID_GETS = [
    "/v1/gatekeeper/l1/network",
    "/v1/gatekeeper/l1/fees",
    f"/v1/gatekeeper/l1/address/{ADDRESS}",
    f"/v1/gatekeeper/l1/tx/{TX_ID}",
]


@pytest.mark.parametrize("path", PAID_GETS)
def test_paid_get_requires_token(client: TestClient, path: str) -> None:
    missing = client.get(path)
    assert missing.status_code == 401
    assert missing.json()["error"] == "origin_token_missing"
    wrong = client.get(path, headers={ORIGIN_TOKEN_HEADER: "x" * 40})
    assert wrong.status_code == 403
    assert wrong.json()["error"] == "origin_token_invalid"
    assert client.get(path, headers={ORIGIN_TOKEN_HEADER: TOKEN[:-1]}).status_code == 403
    assert client.get(path, headers={ORIGIN_TOKEN_HEADER: TOKEN + "t"}).status_code == 403
    assert client.get(path, headers=AUTH).status_code == 200


def test_route_requires_token(client: TestClient, router: FakeRouter) -> None:
    assert client.post("/v1/gatekeeper/route", json={}).status_code == 401
    assert client.post("/v1/gatekeeper/route", json={}, headers={ORIGIN_TOKEN_HEADER: "nope"}).status_code == 403
    assert router.requests == []


def test_empty_token_header_is_missing(client: TestClient) -> None:
    assert client.get("/v1/gatekeeper/l1/fees", headers={ORIGIN_TOKEN_HEADER: ""}).status_code == 401


def test_token_check_is_constant_time(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    assert client.get("/v1/gatekeeper/l1/fees", headers={ORIGIN_TOKEN_HEADER: "y" * 40}).status_code == 403
    assert client.get("/v1/gatekeeper/l1/fees", headers=AUTH).status_code == 200
    assert calls == [(b"y" * 40, TOKEN.encode()), (TOKEN.encode(), TOKEN.encode())]


def test_paid_routes_fail_closed_without_configured_token(tmp_path: Path, l1: FakeL1) -> None:
    application = create_app(
        settings(tmp_path, GATEKEEPER_ORIGIN_TOKEN=None), l1_client=l1, canary_enabled=False, auto_wire=False
    )
    with TestClient(application) as tc:
        for headers in ({}, AUTH):
            response = tc.get("/v1/gatekeeper/l1/network", headers=headers)
            assert response.status_code == 503
            assert response.json()["error"] == "origin_token_not_configured"
        assert tc.post("/v1/gatekeeper/route", json={}).status_code == 503
        assert tc.get("/v1/gatekeeper/health").status_code == 200
    assert l1.calls == []


def test_token_optional_only_when_explicitly_disabled(tmp_path: Path, l1: FakeL1) -> None:
    application = create_app(
        settings(tmp_path, GATEKEEPER_ORIGIN_TOKEN=None, GATEKEEPER_REQUIRE_ORIGIN_TOKEN=False),
        l1_client=l1,
        canary_enabled=False,
        auto_wire=False,
    )
    with TestClient(application) as tc:
        assert tc.get("/v1/gatekeeper/l1/network").status_code == 200


def test_configured_token_enforced_even_if_not_required(tmp_path: Path, l1: FakeL1) -> None:
    application = create_app(
        settings(tmp_path, GATEKEEPER_REQUIRE_ORIGIN_TOKEN=False), l1_client=l1, canary_enabled=False, auto_wire=False
    )
    with TestClient(application) as tc:
        assert tc.get("/v1/gatekeeper/l1/network").status_code == 401
        assert tc.get("/v1/gatekeeper/l1/network", headers=AUTH).status_code == 200


def test_error_responses_are_not_cached(client: TestClient) -> None:
    assert client.get("/v1/gatekeeper/l1/fees").headers["cache-control"] == "no-store"


# ------------------------------------------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------------------------------------------


def test_settings_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("GATEKEEPER_") or name == "CANARY_INTERVAL_SECONDS":
            monkeypatch.delenv(name)
    cfg = GateKeeperApiSettings()
    assert cfg.canary_interval_seconds == 300
    assert cfg.canary_enabled is True
    assert cfg.require_origin_token is True
    assert cfg.origin_token is None
    assert cfg.data_dir == Path("data/gatekeeper")


def test_settings_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEKEEPER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CANARY_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("GATEKEEPER_ORIGIN_TOKEN", TOKEN)
    monkeypatch.setenv(
        "GATEKEEPER_CANARY_TARGETS", json.dumps([{"name": "gateway", "url": "https://gw.example/healthz"}])
    )
    monkeypatch.setenv(
        "GATEKEEPER_PAID_CANARY_TARGET",
        json.dumps({"name": "paid-echo", "url": "https://gw.example/p/echo", "amount_sompi": 1000}),
    )
    cfg = GateKeeperApiSettings()
    assert cfg.canary_interval_seconds == 60
    assert cfg.origin_token is not None and cfg.origin_token.get_secret_value() == TOKEN
    assert TOKEN not in repr(cfg)
    canary_cfg = cfg.canary_config()
    assert canary_cfg.targets[0].name == "gateway"
    assert canary_cfg.paid_target is not None and canary_cfg.paid_target.amount_sompi == 1000


@pytest.mark.parametrize(
    "overrides",
    [
        {"GATEKEEPER_ORIGIN_TOKEN": "short"},
        {"GATEKEEPER_MAX_PER_CALL_SOMPI": 10, "GATEKEEPER_MAX_DAILY_SOMPI": 5},
        {"CANARY_INTERVAL_SECONDS": 1},
        {"GATEKEEPER_PAID_CANARY_TARGET": {"name": "p", "url": "https://x.example", "amount_sompi": 200_000_000}},
        {"GATEKEEPER_CANARY_TARGETS": [{"name": "bad name", "url": "https://x.example"}]},
        {"GATEKEEPER_CANARY_TARGETS": [{"name": "x", "url": "ftp://x.example"}]},
    ],
)
def test_settings_reject_unsafe_values(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        settings(tmp_path, **overrides)


def test_empty_env_values_mean_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEKEEPER_PAID_CANARY_TARGET", "")
    monkeypatch.setenv("GATEKEEPER_ORIGIN_TOKEN", "")
    monkeypatch.setenv("CANARY_INTERVAL_SECONDS", "")
    cfg = GateKeeperApiSettings()
    assert cfg.paid_canary_target is None
    assert cfg.origin_token is None
    assert cfg.canary_interval_seconds == 300


@pytest.mark.parametrize("bad", ["short-secret", "hunter2-not-long-enough"])
def test_invalid_origin_token_error_hides_input(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        settings(tmp_path, GATEKEEPER_ORIGIN_TOKEN=bad)
    text = str(excinfo.value)
    assert bad not in text
    assert "input_value" not in text
    assert excinfo.value.errors()[0]["loc"] == ("GATEKEEPER_ORIGIN_TOKEN",)


def test_blank_token_means_unset(tmp_path: Path) -> None:
    assert settings(tmp_path, GATEKEEPER_ORIGIN_TOKEN="   ").origin_token is None


@pytest.mark.parametrize(
    "url", ["https://user:pw@x.example/", "https://x.example/#frag", "javascript:alert(1)", "http:///nohost"]
)
def test_validate_target_url_rejects(url: str) -> None:
    with pytest.raises(ValueError):
        validate_target_url(url)


# ------------------------------------------------------------------------------------------------------------------
# Paid L1 routes
# ------------------------------------------------------------------------------------------------------------------


def test_l1_network_and_fees(client: TestClient, l1: FakeL1) -> None:
    network = client.get("/v1/gatekeeper/l1/network", headers=AUTH)
    assert network.status_code == 200
    assert network.json()["network"] == "kaspa:testnet-10"
    assert network.json()["sampled_at"].startswith("2026-12-11T08:00:00")
    fees = client.get("/v1/gatekeeper/l1/fees", headers=AUTH)
    assert fees.json()["estimated_tx_fee_sompi"] == 2036
    assert [c[0] for c in l1.calls] == ["network", "fees"]


def test_l1_address_normalizes(client: TestClient, l1: FakeL1) -> None:
    response = client.get(f"/v1/gatekeeper/l1/address/{ADDRESS.upper()}", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["address"] == ADDRESS
    assert l1.calls == [("address", ADDRESS)]


def test_l1_tx_normalizes(client: TestClient, l1: FakeL1) -> None:
    response = client.get(f"/v1/gatekeeper/l1/tx/{TX_ID.upper()}", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"tx_id": TX_ID, "accepted": True}


@pytest.mark.parametrize(
    ("address", "code"),
    [
        ("kaspa:" + "q" * 61, "mainnet_address_forbidden"),
        ("kaspatest:" + "b" * 61, "invalid_address"),
        ("kaspatest:qqq", "invalid_address"),
        ("hello", "invalid_address"),
    ],
)
def test_l1_address_rejected_before_upstream(client: TestClient, l1: FakeL1, address: str, code: str) -> None:
    response = client.get(f"/v1/gatekeeper/l1/address/{address}", headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"] == code
    assert l1.calls == []


@pytest.mark.parametrize("tx_id", ["ab" * 31, "zz" * 32, "ab" * 33])
def test_l1_tx_rejected_before_upstream(client: TestClient, l1: FakeL1, tx_id: str) -> None:
    response = client.get(f"/v1/gatekeeper/l1/tx/{tx_id}", headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_tx_id"
    assert l1.calls == []


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (L1NotFoundError("missing https://api-tn10.kaspa.org/x"), 404, "not_found"),
        (L1DataError("HTTP 500 from https://internal"), 502, "l1_unavailable"),
        (ConfigError("bad"), 422, "invalid_request"),
        (TimeoutError(), 504, "l1_timeout"),
        (RuntimeError("boom"), 502, "l1_unavailable"),
    ],
)
@pytest.mark.parametrize("path", PAID_GETS)
def test_l1_error_mapping(
    client: TestClient, l1: FakeL1, error: BaseException, status: int, code: str, path: str
) -> None:
    l1.error = error
    response = client.get(path, headers=AUTH)
    assert response.status_code == status
    assert response.json()["error"] == code
    assert "http" not in response.json()["message"]


def test_l1_routes_503_without_client(tmp_path: Path) -> None:
    application = create_app(settings(tmp_path), canary_enabled=False, auto_wire=False)
    with TestClient(application) as tc:
        for path in PAID_GETS:
            response = tc.get(path, headers=AUTH)
            assert response.status_code == 503
            assert response.json()["error"] == "l1_unavailable"


# ------------------------------------------------------------------------------------------------------------------
# POST /v1/gatekeeper/route
# ------------------------------------------------------------------------------------------------------------------


def test_route_delegates_to_router(client: TestClient, router: FakeRouter) -> None:
    body = {"method": "POST", "path": "/v1/echo", "body": "{}", "purpose": "demo", "max_spend_sompi": 50_000_000}
    response = client.post("/v1/gatekeeper/route", json=body, headers=AUTH)
    assert response.status_code == 200
    assert RouteResponse.model_validate(response.json()).amount_sompi == 40_000_000
    assert router.requests == [
        RouteRequest(method="POST", path="v1/echo", body="{}", purpose="demo", max_spend_sompi=50_000_000)
    ]


def test_route_accepts_model_result(client: TestClient, router: FakeRouter) -> None:
    router.result = RouteResultModel.model_validate(route_result(payment_mode="on_chain", data="text"))
    response = client.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == 200
    assert response.json()["payment_mode"] == "on_chain"
    assert response.json()["data"] == "text"


def test_route_503_without_router(tmp_path: Path) -> None:
    application = create_app(settings(tmp_path), canary_enabled=False, auto_wire=False)
    with TestClient(application) as tc:
        response = tc.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == 503
    assert response.json()["error"] == "router_unavailable"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (SpendDeniedError("spend_guard_denied", "x"), 429, "spend_guard_denied"),
        (SpendDeniedError("circuit_open", "x"), 429, "circuit_open"),
        (RouteError("no_candidates", "x"), 503, "no_candidates"),
        (RouteError("over_cap", "x"), 503, "over_cap"),
        (RouteError("delivery_failed", "x"), 502, "delivery_failed"),
        (ValueError("bad"), 422, "invalid_route_request"),
        (RuntimeError("secret detail"), 502, "router_error"),
    ],
)
def test_route_error_mapping(client: TestClient, router: FakeRouter, error: Exception, status: int, code: str) -> None:
    router.error = error
    response = client.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == status
    assert response.json()["error"] == code
    assert "secret" not in response.text


@pytest.mark.parametrize(
    "result",
    [
        route_result(response_sha256="nothex"),
        route_result(payment_mode="free"),
        route_result(provider_url="ftp://x"),
        route_result(amount_sompi=-1),
        {"provider_url": "https://x"},
    ],
)
def test_route_rejects_invalid_router_result(client: TestClient, router: FakeRouter, result: dict[str, Any]) -> None:
    router.result = result
    response = client.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == 502
    assert response.json()["error"] == "router_invalid_result"


@pytest.mark.parametrize(
    "body",
    [
        {"method": "GET", "body": "x"},
        {"path": "../etc/passwd"},
        {"path": "https://evil.example/"},
        {"path": "%2e%2e/x"},
        {"method": "TRACE"},
        {"max_spend_sompi": 0},
        {"max_spend_sompi": "5"},
        {"purpose": ""},
        {"unknown": 1},
    ],
)
def test_route_request_validation(client: TestClient, router: FakeRouter, body: dict[str, Any]) -> None:
    assert client.post("/v1/gatekeeper/route", json=body, headers=AUTH).status_code == 422
    assert router.requests == []


def test_candidate_router_adapter() -> None:
    seen: list[tuple[object, list[object]]] = []

    class SmartRouterLike:
        async def route(self, request: Any, candidates: Any) -> BaseModel:
            seen.append((request, list(candidates)))
            return RouteResultModel.model_validate(route_result())

    async def candidates() -> list[object]:
        return ["c1", "c2"]

    adapter = CandidateRouterAdapter(SmartRouterLike(), candidates, request_factory=lambda raw: ("native", raw))
    result = asyncio.run(adapter.route(RouteRequest(path="/a")))
    assert isinstance(result, RouteResultModel)
    native, cands = seen[0]
    assert native == ("native", RouteRequest(path="a").model_dump())
    assert cands == ["c1", "c2"]


def test_candidate_router_adapter_default_factory_uses_router_module(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.SimpleNamespace(RouteRequest=types.SimpleNamespace(model_validate=lambda raw: {"wrapped": raw}))
    monkeypatch.setattr(importlib, "import_module", lambda name: fake)
    seen: list[Any] = []

    class SmartRouterLike:
        async def route(self, request: Any, candidates: Any) -> BaseModel:
            seen.append(request)
            return RouteResultModel.model_validate(route_result())

    async def candidates() -> list[object]:
        return []

    asyncio.run(CandidateRouterAdapter(SmartRouterLike(), candidates).route(RouteRequest()))
    assert seen == [{"wrapped": RouteRequest().model_dump()}]


# ------------------------------------------------------------------------------------------------------------------
# Health feed store
# ------------------------------------------------------------------------------------------------------------------


def test_iso_helpers() -> None:
    assert isoformat_utc(T0) == "2026-12-11T08:00:00.000Z"
    assert parse_iso_utc("2026-12-11T15:00:00+07:00") == T0
    with pytest.raises(ValueError):
        isoformat_utc(datetime(2026, 1, 1))  # noqa: DTZ001
    with pytest.raises(ValueError):
        parse_iso_utc("2026-12-11T08:00:00")


def test_check_result_model_is_strict() -> None:
    with pytest.raises(ValidationError):
        CanaryCheckResult.model_validate({**check().model_dump(), "extra": 1})
    with pytest.raises(ValidationError):
        CanaryCheckResult.model_validate({**check().model_dump(), "checked_at": "yesterday"})
    with pytest.raises(ValidationError):
        CanaryCheckResult.model_validate({**check().model_dump(), "amount_sompi": "5"})
    with pytest.raises(ValidationError):
        CanaryCheckResult.model_validate({**check().model_dump(), "latency_ms": float("inf")})


def test_compute_status_and_uptime() -> None:
    def run(*oks: bool) -> CanaryRun:
        return CanaryRun(run_at=isoformat_utc(T0), checks=[check(ok) for ok in oks])

    assert compute_status([]) == "offline"
    assert compute_status([run(True, True)]) == "healthy"
    assert compute_status([run(False), run(True, False)]) == "degraded"
    assert compute_status([run(True), run(False, False)]) == "down"
    assert compute_status([run()]) == "down"
    assert compute_uptime_pct([]) == 0.0
    assert compute_uptime_pct([run(True, True), run(True, False)]) == 75.0
    assert compute_uptime_pct([run(True, False, False)]) == 33.33


def test_store_persists_and_reloads(tmp_path: Path, clock: FakeClock) -> None:
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(True), check(False, target="l1")])
    clock.advance(minutes=5)
    store.record_run([check(True), check(True, target="l1")])
    reloaded = HealthFeedStore(tmp_path, clock=clock)
    assert len(reloaded.runs()) == 2
    feed = reloaded.build_feed(canary_interval_seconds=300, spend_today_sompi=10, daily_cap_sompi=100)
    assert feed.status == "healthy"
    assert feed.last_24h_runs == 2
    assert feed.uptime_24h_pct == 75.0
    assert [c.target for c in feed.checks] == ["gw", "l1"]
    assert feed.updated_at == "2026-12-11T08:05:00.000Z"
    on_disk = json.loads((tmp_path / FEED_FILENAME).read_text())
    assert on_disk["version"] == 1 and len(on_disk["runs"]) == 2


def test_store_prunes_runs_older_than_24h(tmp_path: Path, clock: FakeClock) -> None:
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(False)])
    clock.advance(hours=23)
    store.record_run([check(True)])
    assert len(store.runs()) == 2
    clock.advance(hours=1, seconds=1)
    assert len(store.runs()) == 1
    store.record_run([check(True)])
    on_disk = json.loads((tmp_path / FEED_FILENAME).read_text())
    assert len(on_disk["runs"]) == 2
    feed = store.build_feed(canary_interval_seconds=300, spend_today_sompi=0, daily_cap_sompi=0)
    assert feed.uptime_24h_pct == 100.0
    clock.advance(hours=48)
    assert HealthFeedStore(tmp_path, clock=clock).runs() == []
    assert store.build_feed(canary_interval_seconds=300, spend_today_sompi=0, daily_cap_sompi=0).status == "offline"


def test_store_orders_runs_by_time(tmp_path: Path, clock: FakeClock) -> None:
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(True)], run_at=T0)
    store.record_run([check(False)], run_at=T0 - timedelta(minutes=5))
    assert compute_status(store.runs()) == "healthy"


@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", json.dumps({"version": 2, "runs": []}), json.dumps({"version": 1, "runs": [{"x": 1}]}), ""],
)
def test_store_tolerates_corrupt_file(tmp_path: Path, clock: FakeClock, content: str) -> None:
    (tmp_path / FEED_FILENAME).write_text(content)
    store = HealthFeedStore(tmp_path, clock=clock)
    assert store.runs() == []
    store.record_run([check(True)])
    assert len(HealthFeedStore(tmp_path, clock=clock).runs()) == 1


def test_store_missing_dir_is_created_on_write(tmp_path: Path, clock: FakeClock) -> None:
    data_dir = tmp_path / "nested" / "gk"
    store = HealthFeedStore(data_dir, clock=clock)
    assert not data_dir.exists()
    store.record_run([check(True)])
    assert (data_dir / FEED_FILENAME).is_file()


def test_store_unreadable_path_starts_empty(tmp_path: Path, clock: FakeClock) -> None:
    (tmp_path / FEED_FILENAME).mkdir()
    assert HealthFeedStore(tmp_path, clock=clock).runs() == []


def test_store_atomic_write_keeps_old_file_on_failure(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(True)])
    before = (tmp_path / FEED_FILENAME).read_text()

    def boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("gatekeeper.health_feed.os.replace", boom)
    with pytest.raises(OSError):
        store.record_run([check(False)])
    assert (tmp_path / FEED_FILENAME).read_text() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [FEED_FILENAME]
    assert len(store.runs()) == 1


def test_store_rejects_bad_window(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        HealthFeedStore(tmp_path, window=timedelta(0))


def test_health_route_reflects_store(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(True), check(False, target="l1")])
    application = create_app(
        settings(tmp_path), health_store=store, spend_guard=guard, canary_enabled=False, auto_wire=False
    )
    with TestClient(application) as tc:
        body = tc.get("/v1/gatekeeper/health").json()
    assert body["status"] == "degraded"
    assert body["last_24h_runs"] == 1
    assert body["uptime_24h_pct"] == 50.0
    assert len(body["checks"]) == 2


# ------------------------------------------------------------------------------------------------------------------
# Canary
# ------------------------------------------------------------------------------------------------------------------


def mock_http(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


def default_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == "ok.example":
        return httpx.Response(200, json={"ok": True})
    if host == "fail.example":
        return httpx.Response(500)
    if host == "cf.example":
        return httpx.Response(403, headers={"cf-mitigated": "challenge"})
    if host == "redirect.example":
        return httpx.Response(302, headers={"location": "https://ok.example/"})
    raise httpx.ConnectError("refused", request=request)


TARGETS = (
    CanaryTarget(name="ok", url="https://ok.example/healthz"),
    CanaryTarget(name="fail", url="https://fail.example/healthz"),
    CanaryTarget(name="cf", url="https://cf.example/healthz"),
    CanaryTarget(name="redirect", url="https://redirect.example/"),
    CanaryTarget(name="down", url="https://down.example/"),
)
PAID = PaidCanaryTarget(name="paid-echo", url="https://gw.example/p/echo", amount_sompi=300)
OK_OUTCOME = PaidProbeOutcome(status_code=200, tx_id=TX_ID)


def runner(
    tmp_path: Path,
    clock: FakeClock,
    *,
    targets: tuple[CanaryTarget, ...] = (),
    l1: FakeL1 | None = None,
    guard: FakeGuard | None = None,
    probe: FakePaidProbe | None = None,
    paid: PaidCanaryTarget | None = PAID,
    every: int = 1,
    interval: float = 300.0,
    handler: Callable[[httpx.Request], httpx.Response] = default_handler,
) -> CanaryRunner:
    config = CanaryConfig(
        interval_seconds=interval, probe_timeout_seconds=2.0, paid_every_cycles=every, targets=targets, paid_target=paid
    )
    return CanaryRunner(
        HealthFeedStore(tmp_path, clock=clock),
        config,
        http_client=mock_http(handler),
        l1_client=l1,
        spend_guard=guard,
        paid_probe=probe,
        clock=clock,
    )


def test_canary_free_probes(tmp_path: Path, clock: FakeClock) -> None:
    r = runner(tmp_path, clock, targets=TARGETS)
    run = asyncio.run(r.run_once())
    by_target = {c.target: c for c in run.checks}
    assert by_target["ok"].ok and by_target["ok"].status_code == 200 and by_target["ok"].error is None
    assert by_target["fail"].error == "http_500" and not by_target["fail"].ok
    assert by_target["cf"].error == "cloudflare_challenge" and by_target["cf"].status_code == 403
    assert by_target["redirect"].error == "http_302"
    assert by_target["down"].error == "ConnectError" and by_target["down"].status_code is None
    assert all(c.payment_mode == "free" and c.amount_sompi == 0 for c in run.checks)
    assert "example" not in json.dumps([c.model_dump() for c in run.checks])
    assert compute_status(HealthFeedStore(tmp_path, clock=clock).runs()) == "degraded"


def test_canary_probe_timeout(tmp_path: Path, clock: FakeClock) -> None:
    class SlowL1(FakeL1):
        async def get_network_status(self) -> NetworkStatus:
            await asyncio.sleep(10)
            return NetworkStatus()

    config = CanaryConfig(probe_timeout_seconds=0.01)
    r = CanaryRunner(HealthFeedStore(tmp_path, clock=clock), config, l1_client=SlowL1(), clock=clock)
    run = asyncio.run(r.run_once())
    assert run.checks[0].error == "TimeoutError"


@pytest.mark.parametrize(
    ("l1", "ok", "error"),
    [
        (FakeL1(), True, None),
        (FakeL1(synced=False), False, "not_synced"),
        (FakeL1(error=L1DataError("https://secret")), False, "L1DataError"),
    ],
)
def test_canary_l1_probe(tmp_path: Path, clock: FakeClock, l1: FakeL1, ok: bool, error: str | None) -> None:
    run = asyncio.run(runner(tmp_path, clock, l1=l1, paid=None).run_once())
    (result,) = run.checks
    assert result.target == "kaspa-tn10-l1" and result.kind == "l1_network"
    assert result.ok is ok and result.error == error and result.status_code is None


def test_canary_paid_probe_commits(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    run = asyncio.run(runner(tmp_path, clock, guard=guard, probe=probe).run_once())
    (paid,) = run.checks
    assert paid.ok and paid.kind == "paid_402" and paid.payment_mode == "on_chain" and paid.amount_sompi == 300
    assert guard.commits == [("r1", 300, TX_ID)]
    assert guard.spent == 300 and guard.held == {}


def test_canary_paid_actual_amount_never_exceeds_reservation(
    tmp_path: Path, clock: FakeClock, guard: FakeGuard
) -> None:
    probe = FakePaidProbe(outcome=PaidProbeOutcome(status_code=200, actual_sompi=100))
    asyncio.run(runner(tmp_path, clock, guard=guard, probe=probe).run_once())
    assert guard.commits == [("r1", 100, None)]
    probe.outcome = PaidProbeOutcome(status_code=200, actual_sompi=10_000)
    asyncio.run(runner(tmp_path, clock, guard=guard, probe=probe).run_once())
    assert guard.commits[-1] == ("r2", 300, None)


def test_canary_paid_skipped_when_cap_reached(tmp_path: Path, clock: FakeClock) -> None:
    guard = FakeGuard(max_daily_sompi=500, spent=300)
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    r = runner(tmp_path, clock, targets=TARGETS[:1], guard=guard, probe=probe)
    run = asyncio.run(r.run_once())
    assert [c.target for c in run.checks] == ["ok"]
    assert guard.reserve_calls == 0 and probe.calls == 0
    assert compute_status(HealthFeedStore(tmp_path, clock=clock).runs()) == "healthy"


def test_canary_paid_skipped_when_reserve_denied(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    guard.reserve_error = SpendCapExceededError("daily cap")
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    r = runner(tmp_path, clock, targets=TARGETS[:1], guard=guard, probe=probe)
    run = asyncio.run(r.run_once())
    assert [c.target for c in run.checks] == ["ok"]
    assert probe.calls == 0 and guard.commits == [] and guard.releases == []


def test_canary_paid_stops_at_cap_over_cycles(tmp_path: Path, clock: FakeClock) -> None:
    guard = FakeGuard(max_daily_sompi=1_000)
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    r = runner(tmp_path, clock, guard=guard, probe=probe)

    async def cycles() -> None:
        for _ in range(5):
            await r.run_once()

    asyncio.run(cycles())
    assert probe.calls == 3
    assert guard.spent == 900
    assert len(HealthFeedStore(tmp_path, clock=clock).runs()) == 5


def test_canary_paid_not_sent_releases(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    probe = FakePaidProbe(error=PaidProbeNotSentError("no utxo"))
    run = asyncio.run(runner(tmp_path, clock, guard=guard, probe=probe).run_once())
    (paid,) = run.checks
    assert not paid.ok and paid.amount_sompi == 0 and paid.error == "PaidProbeNotSentError"
    assert guard.releases == ["r1"] and guard.commits == [] and guard.spent == 0


@pytest.mark.parametrize("error", [RuntimeError("broadcast then 500"), TimeoutError()])
def test_canary_paid_unknown_error_commits(
    tmp_path: Path, clock: FakeClock, guard: FakeGuard, error: BaseException
) -> None:
    probe = FakePaidProbe(error=error)
    run = asyncio.run(runner(tmp_path, clock, guard=guard, probe=probe).run_once())
    (paid,) = run.checks
    assert not paid.ok and paid.amount_sompi == 300
    assert guard.commits == [("r1", 300, None)] and guard.releases == []


def test_canary_paid_non_2xx_commits_and_fails(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    probe = FakePaidProbe(outcome=PaidProbeOutcome(status_code=502, tx_id=TX_ID))
    run = asyncio.run(runner(tmp_path, clock, guard=guard, probe=probe).run_once())
    assert run.checks[0].error == "http_502" and run.checks[0].status_code == 502
    assert guard.commits == [("r1", 300, TX_ID)]


def test_canary_paid_cancelled_commits(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    started = asyncio.Event()

    class HangingProbe:
        async def __call__(self, target: PaidCanaryTarget) -> PaidProbeOutcome:
            started.set()
            await asyncio.sleep(10)
            return OK_OUTCOME

    config = CanaryConfig(probe_timeout_seconds=30, paid_target=PAID)
    r = CanaryRunner(
        HealthFeedStore(tmp_path, clock=clock), config, spend_guard=guard, paid_probe=HangingProbe(), clock=clock
    )

    async def scenario() -> None:
        task = asyncio.create_task(r.run_once())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert guard.commits == [("r1", 300, None)] and guard.held == {}


def test_canary_commit_failure_does_not_crash(tmp_path: Path, clock: FakeClock) -> None:
    class BadCommitGuard(FakeGuard):
        def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object:
            raise RuntimeError("sqlite busy")

    probe = FakePaidProbe(outcome=OK_OUTCOME)
    run = asyncio.run(runner(tmp_path, clock, guard=BadCommitGuard(), probe=probe).run_once())
    assert run.checks[0].ok


def test_canary_paid_every_n_cycles(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    guard.max_daily_sompi = 10_000
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    r = runner(tmp_path, clock, guard=guard, probe=probe, every=3)

    async def cycles() -> None:
        for _ in range(7):
            await r.run_once()

    asyncio.run(cycles())
    assert probe.calls == 3  # cycles 1, 4, 7
    assert r.cycles == 7


def test_canary_paid_needs_guard_and_probe(tmp_path: Path, clock: FakeClock, guard: FakeGuard) -> None:
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    assert asyncio.run(runner(tmp_path, clock, probe=probe).run_once()).checks == []
    assert asyncio.run(runner(tmp_path, clock, guard=guard).run_once()).checks == []
    assert probe.calls == 0 and guard.reserve_calls == 0


def test_paid_outcome_validates_tx_id() -> None:
    with pytest.raises(ValidationError):
        PaidProbeOutcome(status_code=200, tx_id="XYZ")
    with pytest.raises(ValidationError):
        PaidProbeOutcome(status_code=99)


def test_run_forever_survives_failing_cycle_and_stops(tmp_path: Path, clock: FakeClock) -> None:
    r = runner(tmp_path, clock, targets=TARGETS[:1], interval=0.001, paid=None)
    original = r.run_once
    calls = 0

    async def flaky() -> CanaryRun:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("store exploded")
        return await original()

    r.run_once = flaky  # type: ignore[method-assign]

    async def scenario() -> None:
        r.start()
        assert r.running
        # Wait until 3 runs are persisted (calls counts a cycle as soon as it starts, and stop() may
        # cancel a cycle before its run is written), bounded by a timeout.
        for _ in range(1000):
            if len(HealthFeedStore(tmp_path, clock=clock).runs()) >= 3:
                break
            await asyncio.sleep(0.005)
        await r.stop()
        assert not r.running

    asyncio.run(scenario())
    assert calls >= 4
    assert len(HealthFeedStore(tmp_path, clock=clock).runs()) >= 3


def test_runner_owns_and_closes_default_http_client(tmp_path: Path, clock: FakeClock) -> None:
    r = CanaryRunner(HealthFeedStore(tmp_path, clock=clock), CanaryConfig(), clock=clock)

    async def scenario() -> None:
        client = r._client()
        assert r._client() is client
        await r.stop()
        assert client.is_closed

    asyncio.run(scenario())


def test_lifespan_starts_and_stops_canary(tmp_path: Path, clock: FakeClock, l1: FakeL1) -> None:
    store = HealthFeedStore(tmp_path, clock=clock)
    application = create_app(
        settings(tmp_path),
        l1_client=l1,
        health_store=store,
        canary_enabled=True,
        auto_wire=False,
        clock=clock,
    )
    state = application.state.gatekeeper
    with TestClient(application) as tc:
        assert state.runner is not None and state.runner.running
        for _ in range(400):
            if store.runs():
                break
            asyncio.run(asyncio.sleep(0.005))
        body = tc.get("/v1/gatekeeper/health").json()
        assert body["last_24h_runs"] >= 1
        assert body["status"] == "healthy"
    assert not state.runner.running


def test_canary_disabled_by_settings(tmp_path: Path) -> None:
    application = create_app(settings(tmp_path, GATEKEEPER_CANARY_ENABLED=False), auto_wire=False)
    with TestClient(application):
        assert not application.state.gatekeeper.runner.running


# ------------------------------------------------------------------------------------------------------------------
# Auto-wiring of PR 1 (gatekeeper.l1_data / gatekeeper.spend_guard)
# ------------------------------------------------------------------------------------------------------------------


def test_fake_guard_satisfies_protocol(guard: FakeGuard) -> None:
    assert isinstance(guard, SpendGuardProtocol)


def test_load_spend_guard_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> types.ModuleType:
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(importlib, "import_module", missing)
    assert load_spend_guard(tmp_path, max_per_call_sompi=1, max_daily_sompi=2) is None


def test_load_spend_guard_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[tuple[Path, int, int]] = []

    def factory(data_dir: Path, *, max_per_call_sompi: int, max_daily_sompi: int) -> FakeGuard:
        built.append((data_dir, max_per_call_sompi, max_daily_sompi))
        return FakeGuard()

    monkeypatch.setattr(importlib, "import_module", lambda name: types.SimpleNamespace(SpendGuard=factory))
    assert isinstance(load_spend_guard(tmp_path, max_per_call_sompi=1, max_daily_sompi=2), FakeGuard)
    assert built == [(tmp_path, 1, 2)]
    monkeypatch.setattr(importlib, "import_module", lambda name: types.SimpleNamespace(SpendGuard=lambda *a, **k: 1))
    with pytest.raises(TypeError):
        load_spend_guard(tmp_path, max_per_call_sompi=1, max_daily_sompi=2)


def test_auto_wire_without_pr1_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> types.ModuleType:
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(importlib, "import_module", missing)
    monkeypatch.setattr(importlib, "import_module", missing)
    application = create_app(settings(tmp_path), canary_enabled=False)
    with TestClient(application) as tc:
        assert tc.get("/v1/gatekeeper/l1/network", headers=AUTH).status_code == 503
        assert tc.get("/v1/gatekeeper/health").status_code == 200
        assert application.state.gatekeeper.spend_guard is None


def test_auto_wire_with_pr1_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []

    class WiredL1(FakeL1):
        async def aclose(self) -> None:
            closed.append(True)

    l1_module = types.SimpleNamespace(L1DataClient=types.SimpleNamespace(from_settings=lambda s: WiredL1()))
    config_module = types.SimpleNamespace(load_settings=lambda: object())
    guard = FakeGuard(spent=42)
    modules = {
        "gatekeeper.l1_data": l1_module,
        "gatekeeper.config": config_module,
        "gatekeeper.spend_guard": types.SimpleNamespace(SpendGuard=lambda *a, **k: guard),
    }
    # importlib and importlib are the same module object: one dispatcher serves both.
    monkeypatch.setattr(importlib, "import_module", lambda name: modules[name])
    application = create_app(settings(tmp_path), canary_enabled=False)
    with TestClient(application) as tc:
        assert tc.get("/v1/gatekeeper/l1/network", headers=AUTH).status_code == 200
        assert tc.get("/v1/gatekeeper/health").json()["spend_today_sompi"] == 42
    assert closed == [True]


def test_auto_wire_rejects_non_conforming_l1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    modules = {
        "gatekeeper.l1_data": types.SimpleNamespace(L1DataClient=types.SimpleNamespace(from_settings=lambda s: 1)),
        "gatekeeper.config": types.SimpleNamespace(load_settings=lambda: object()),
    }
    monkeypatch.setattr(importlib, "import_module", lambda name: modules[name])
    application = create_app(settings(tmp_path), canary_enabled=False, spend_guard=FakeGuard())
    with pytest.raises(TypeError), TestClient(application):
        pass


def test_injected_collaborators_win_over_auto_wire(tmp_path: Path, l1: FakeL1, guard: FakeGuard) -> None:
    application = create_app(settings(tmp_path), l1_client=l1, spend_guard=guard, canary_enabled=False)
    with TestClient(application):
        assert application.state.gatekeeper.l1_client is l1
        assert application.state.gatekeeper.spend_guard is guard


def test_real_pr1_spend_guard_plugs_in(tmp_path: Path, clock: FakeClock) -> None:
    spend_guard = pytest.importorskip("gatekeeper.spend_guard")
    real = spend_guard.SpendGuard(tmp_path / "ledger", max_per_call_sompi=300, max_daily_sompi=600)
    assert isinstance(real, SpendGuardProtocol)
    probe = FakePaidProbe(outcome=OK_OUTCOME)
    r = CanaryRunner(
        HealthFeedStore(tmp_path, clock=clock),
        CanaryConfig(paid_every_cycles=1, paid_target=PAID),
        spend_guard=real,
        paid_probe=probe,
        clock=clock,
    )

    async def cycles() -> None:
        for _ in range(3):
            await r.run_once()

    asyncio.run(cycles())
    assert probe.calls == 2
    assert real.get_spend_summary().today_spent_sompi == 600


# ------------------------------------------------------------------------------------------------------------------
# QA round 1: M1 staleness, M2 bounded probes, L1-L5
# ------------------------------------------------------------------------------------------------------------------


def feed_after(tmp_path: Path, age_seconds: float, interval: int, *, ok: bool = True) -> PublicHealthFeed:
    clock = FakeClock()
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(ok)], run_at=clock.now)
    clock.advance(seconds=age_seconds)
    return store.build_feed(canary_interval_seconds=interval, spend_today_sompi=0, daily_cap_sompi=0)


def test_staleness_threshold_values() -> None:
    from gatekeeper.health_feed import staleness_threshold_seconds

    assert staleness_threshold_seconds(60) == 900
    assert staleness_threshold_seconds(300) == 900
    assert staleness_threshold_seconds(600) == 1800


@pytest.mark.parametrize(
    ("interval", "age", "expected"),
    [
        (300, 0, "healthy"),
        (300, 899, "healthy"),
        (300, 900, "healthy"),  # stale only when strictly older than the threshold
        (300, 901, "offline"),
        (300, 23 * 3600 + 50 * 60, "offline"),
        (60, 899, "healthy"),
        (60, 901, "offline"),
        (600, 1799, "healthy"),
        (600, 1801, "offline"),
    ],
)
def test_stale_latest_run_reports_offline(tmp_path: Path, interval: int, age: float, expected: str) -> None:
    feed = feed_after(tmp_path, age, interval)
    assert feed.status == expected
    assert feed.last_24h_runs == 1
    assert len(feed.checks) == 1


def test_stale_degraded_run_reports_offline(tmp_path: Path) -> None:
    clock = FakeClock()
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(True), check(False, target="l1")], run_at=clock.now)
    clock.advance(hours=2)
    assert store.build_feed(canary_interval_seconds=300, spend_today_sompi=0, daily_cap_sompi=0).status == "offline"


def test_health_route_reports_offline_when_canary_is_stale(tmp_path: Path) -> None:
    clock = FakeClock()
    store = HealthFeedStore(tmp_path, clock=clock)
    store.record_run([check(True)], run_at=clock.now)
    clock.advance(hours=23, minutes=50)
    application = create_app(settings(tmp_path), health_store=store, canary_enabled=False, auto_wire=False, clock=clock)
    with TestClient(application) as tc:
        assert tc.get("/v1/gatekeeper/health").json()["status"] == "offline"


class CountingStream(httpx.AsyncByteStream):
    def __init__(self, chunks: int, chunk_size: int) -> None:
        self.chunks = chunks
        self.chunk_size = chunk_size
        self.yielded = 0
        self.closed = False

    async def __aiter__(self) -> Any:
        for _ in range(self.chunks):
            self.yielded += 1
            yield b"x" * self.chunk_size

    async def aclose(self) -> None:
        self.closed = True


def test_free_probe_never_reads_oversized_body(tmp_path: Path, clock: FakeClock) -> None:
    import time

    stream = CountingStream(chunks=64, chunk_size=1024 * 1024)  # 64 MiB if fully consumed

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    r = runner(
        tmp_path, clock, targets=(CanaryTarget(name="big", url="https://big.example/"),), paid=None, handler=handler
    )
    started = time.perf_counter()
    run = asyncio.run(r.run_once())
    assert time.perf_counter() - started < 5
    (result,) = run.checks
    assert result.ok and result.status_code == 200
    assert stream.yielded == 0
    assert stream.closed


def test_free_probe_oversized_error_body_still_reports_status(tmp_path: Path, clock: FakeClock) -> None:
    stream = CountingStream(chunks=32, chunk_size=1024 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, stream=stream, headers={"cf-mitigated": "challenge"})

    r = runner(
        tmp_path, clock, targets=(CanaryTarget(name="big", url="https://big.example/"),), paid=None, handler=handler
    )
    (result,) = asyncio.run(r.run_once()).checks
    assert not result.ok and result.error == "cloudflare_challenge" and result.status_code == 503
    assert stream.yielded == 0 and stream.closed


class BogusCodeError(RuntimeError):
    code = "spend_guard_denied"


class BogusCodeValueError(ValueError):
    code = "over_cap"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [(BogusCodeError("x"), 502, "router_error"), (BogusCodeValueError("x"), 422, "invalid_route_request")],
)
def test_route_ignores_code_on_non_router_exceptions(
    client: TestClient, router: FakeRouter, error: Exception, status: int, code: str
) -> None:
    router.error = error
    response = client.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == status
    assert response.json()["error"] == code


@pytest.mark.parametrize("code", ["Spend_Denied", "x" * 65, "<script>", "a b", "", "9abc", "https://evil.example"])
def test_route_rejects_malformed_router_code(client: TestClient, router: FakeRouter, code: str) -> None:
    router.error = RouteError(code, "x")
    response = client.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == 502
    assert response.json()["error"] == "router_error"


def test_route_malformed_spend_denied_code_falls_back(client: TestClient, router: FakeRouter) -> None:
    router.error = SpendDeniedError("BAD CODE", "x")
    response = client.post("/v1/gatekeeper/route", json={}, headers=AUTH)
    assert response.status_code == 429
    assert response.json()["error"] == "spend_guard_denied"


@pytest.mark.parametrize(
    "body",
    [
        {"path": "a" * 2049},
        {"method": "POST", "body": "b" * 65_537},
        {"method": "POST", "body": "é" * 32_769},
    ],
)
def test_route_rejects_oversized_fields(client: TestClient, router: FakeRouter, body: dict[str, Any]) -> None:
    response = client.post("/v1/gatekeeper/route", json=body, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"
    assert router.requests == []


def test_route_accepts_fields_at_the_limit(client: TestClient, router: FakeRouter) -> None:
    response = client.post(
        "/v1/gatekeeper/route", json={"method": "POST", "path": "a" * 2048, "body": "b" * 65_536}, headers=AUTH
    )
    assert response.status_code == 200


def test_validation_error_uses_contract_shape_without_echo(client: TestClient) -> None:
    secret = "my-secret-input-value"
    response = client.post("/v1/gatekeeper/route", json={"method": secret, "unknown_field": secret}, headers=AUTH)
    assert response.status_code == 422
    body = response.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == "validation_error"
    assert secret not in response.text
    assert "input" not in response.text


def test_malformed_json_uses_contract_shape(client: TestClient) -> None:
    response = client.post(
        "/v1/gatekeeper/route", content=b'{"secret-fragment": ', headers={**AUTH, "content-type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"
    assert "secret-fragment" not in response.text


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("GET", "/does-not-exist", 404, "not_found"),
        ("GET", "/v1/gatekeeper/route", 405, "method_not_allowed"),
        ("DELETE", "/healthz", 405, "method_not_allowed"),
    ],
)
def test_http_errors_use_contract_shape(client: TestClient, method: str, path: str, status: int, code: str) -> None:
    response = client.request(method, path, headers=AUTH)
    assert response.status_code == status
    assert response.json() == {"error": code, "message": code.replace("_", " ")}


def test_oversized_request_body_rejected_with_413(client: TestClient, router: FakeRouter) -> None:
    payload = json.dumps({"method": "POST", "body": "z" * 200_000})
    response = client.post(
        "/v1/gatekeeper/route", content=payload, headers={**AUTH, "content-type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json()["error"] == "payload_too_large"


def test_chunked_oversized_request_body_rejected_with_413(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(20):
            yield b"q" * 10_000

    response = client.post(
        "/v1/gatekeeper/route", content=chunks(), headers={**AUTH, "content-type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json()["error"] == "payload_too_large"


@pytest.mark.parametrize("path", ["/healthz/", "/v1/gatekeeper/health/", "/v1/gatekeeper/l1/fees/"])
def test_no_slash_redirects(client: TestClient, path: str) -> None:
    response = client.get(path, headers={"host": "evil.example"}, follow_redirects=False)
    assert response.status_code == 404
    assert "location" not in response.headers
    assert response.json()["error"] == "not_found"


def test_health_route_runs_sync_io_off_the_event_loop(tmp_path: Path, guard: FakeGuard) -> None:
    import threading

    threads: list[int] = []

    class TrackingStore(HealthFeedStore):
        def build_feed(self, **kwargs: Any) -> PublicHealthFeed:
            threads.append(threading.get_ident())
            return super().build_feed(**kwargs)

    class TrackingGuard(FakeGuard):
        def get_spend_summary(self) -> FakeSummary:
            threads.append(threading.get_ident())
            return super().get_spend_summary()

    application = create_app(
        settings(tmp_path),
        health_store=TrackingStore(tmp_path),
        spend_guard=TrackingGuard(),
        canary_enabled=False,
        auto_wire=False,
    )
    with TestClient(application) as tc:
        main_thread = threading.get_ident()
        assert tc.get("/v1/gatekeeper/health").status_code == 200
    assert len(threads) == 2
    assert all(t != main_thread for t in threads)
