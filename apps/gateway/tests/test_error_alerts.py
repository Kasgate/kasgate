import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import error_alerts, security
from app.config import get_settings
from app.deps import get_sessionmaker
from app.error_alerts import ErrorAlerts, install_error_alerts
from app.main import create_app
from app.models import Merchant, OnboardingSession, PayLink

SECRET = "test-alert-signing-secret"
URL = "https://alerts.example.test/hook"
DEMO = uuid.UUID("11111111-1111-4111-8111-111111111111")
WALLET = "kaspa:qexamplewalletaddress0123456789"
EMAIL = "customer@example.com"
API_KEY = "kg_" + "a" * 40


@dataclass
class Harness:
    app: FastAPI
    client: httpx.AsyncClient
    redis: Any
    configure: Callable[..., None]
    sent: list[httpx.Request] = field(default_factory=list)
    now: datetime = datetime(2026, 12, 31, 22, 0, tzinfo=UTC)
    mode: str = "ok"
    release: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def alerts(self) -> ErrorAlerts:
        return self.app.state.error_alerts  # type: ignore[no-any-return]

    async def call(self, method: str, path: str, drain: bool = True, **kwargs: Any) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        if drain:
            await self.alerts.drain()
        return response

    @property
    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.sent]


class CheckFailure(Exception):
    pass


def build() -> FastAPI:
    app = FastAPI()
    router = APIRouter()

    @router.api_route("/v1/onboarding/sessions/{session_id}", methods=["GET"])
    @router.api_route("/v1/pay/sessions/{session_id}", methods=["GET"])
    @router.api_route("/v1/other/{session_id}", methods=["GET"])
    async def fail(session_id: str, request: Request) -> JSONResponse:
        return await respond(request, session_id)

    @router.post("/v1/pay/sessions")
    async def create(request: Request) -> JSONResponse:
        await request.body()
        return await respond(request, "")

    @router.get("/v1/pay/links/public/{slug}")
    async def public_link(slug: str, request: Request) -> JSONResponse:
        return await respond(request, slug)

    @router.get("/v1/pay/links/{link_id}")
    async def link(link_id: str, request: Request) -> JSONResponse:
        return await respond(request, link_id)

    return_router = APIRouter(prefix="/v1")
    stable = APIRouter(prefix="/pay/stablecoin")

    @stable.get("/config")
    async def stable_config(request: Request) -> JSONResponse:
        return await respond(request, "")

    return_router.include_router(stable)
    app.include_router(router)
    app.include_router(return_router)
    for i in range(25):
        add_numbered(app, i)
    install_error_alerts(app)
    return app


def add_numbered(app: FastAPI, i: int) -> None:
    async def endpoint() -> JSONResponse:
        return JSONResponse(status_code=500, content={"error": "internal"})

    app.add_api_route(f"/v1/onboarding/failure{i}", endpoint, methods=["GET"])


async def respond(request: Request, identifier: str) -> JSONResponse:
    mode = request.headers.get("x-test-mode", "503")
    if mode == "raise":
        raise CheckFailure(f"{WALLET} {EMAIL} {API_KEY}")
    if mode.startswith("code:"):
        _, status, code = mode.split(":", 2)
        return JSONResponse(status_code=int(status), content={"error": code, "message": f"{WALLET} {EMAIL}"})
    status = int(mode)
    return JSONResponse(status_code=status, content={"error": "internal", "message": f"{WALLET} {EMAIL} {identifier}"})


@pytest.fixture
async def h(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    app = build()
    app.state.redis = redis
    holder: dict[str, Any] = {}

    # Mainnet validation requires extra infrastructure settings; copy the valid test settings instead.
    initial = get_settings().model_copy(
        update={
            "kaspa_network": "kaspa:mainnet",
            "kasgate_alert_webhook_url": URL,
            "kasgate_alert_webhook_secret": error_alerts_secret(),
            "kasgate_alert_ignore_merchant_ids": "",
        }
    )
    holder["settings"] = initial
    monkeypatch.setattr(error_alerts, "get_settings", lambda: holder["settings"])

    def update(**values: Any) -> None:
        holder["settings"] = holder["settings"].model_copy(update=values)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://gateway.test"
    ) as client:
        harness = Harness(app=app, client=client, redis=redis, configure=update)
        app.state.error_alerts.clock = lambda: harness.now

        async def receiver(request: httpx.Request) -> httpx.Response:
            harness.sent.append(request)
            if harness.mode == "fail":
                raise httpx.ConnectError("connection failed", request=request)
            if harness.mode == "slow":
                await harness.release.wait()
            if harness.mode == "500":
                return httpx.Response(500)
            return httpx.Response(204)

        monkeypatch.setattr(
            error_alerts, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(receiver))
        )
        try:
            yield harness
        finally:
            harness.release.set()
            await app.state.error_alerts.close()
            await redis.aclose()


def error_alerts_secret() -> SecretStr:
    return SecretStr(SECRET)


@pytest.mark.parametrize(
    ("path", "route", "flow"),
    [
        ("/v1/onboarding/sessions/setup-123", "/v1/onboarding/sessions/{session_id}", "guided_store_setup"),
        ("/v1/pay/sessions/pay_123", "/v1/pay/sessions/{session_id}", "checkout"),
        ("/v1/pay/stablecoin/config", "/v1/pay/stablecoin/config", "checkout"),
        ("/v1/pay/links/public/my-shop", "/v1/pay/links/public/{slug}", "pay_links"),
    ],
)
async def test_flows_use_route_templates(h: Harness, path: str, route: str, flow: str) -> None:
    response = await h.call("GET", path)
    assert response.status_code == 503
    assert len(h.payloads) == 1
    payload = h.payloads[0]
    assert set(payload) == {"route", "flow", "error_type", "first_seen", "last_seen", "count", "request_id", "network"}
    assert payload["route"] == route
    assert payload["flow"] == flow
    assert payload["error_type"] == "http_5xx_503"
    assert payload["count"] == 1
    assert payload["network"] == "kaspa:mainnet"
    assert payload["first_seen"] == payload["last_seen"] == "2026-12-31T22:00:00Z"
    assert re.fullmatch(r"[0-9a-f]{32}", payload["request_id"])


@pytest.mark.parametrize("status", [200, 400, 401, 402, 409, 410, 422, 429])
async def test_non_server_errors_are_skipped(h: Harness, status: int) -> None:
    await h.call("GET", "/v1/pay/sessions/pay_123", headers={"x-test-mode": str(status)})
    assert h.sent == []


async def test_unrelated_routes_are_skipped(h: Harness) -> None:
    await h.call("GET", "/v1/other/abc")
    assert h.sent == []
    assert error_alerts.flow_for("/v1/pay/links-other") is None
    assert error_alerts.flow_for("/v1/pay/orders") is None


@pytest.mark.parametrize(
    "code",
    ["invalid_payment_header", "malformed_payment_header", "quote_expired", "session_expired", "rate_limited"],
)
async def test_expected_payment_errors_are_skipped(h: Harness, code: str) -> None:
    for status in (400, 500):
        await h.call("GET", "/v1/pay/sessions/pay_123", headers={"x-test-mode": f"code:{status}:{code}"})
    assert h.sent == []
    assert await h.redis.keys("kasgate:error_alerts:*") == []


def test_skipped_exceptions() -> None:
    from app.pay_checkout import PayApiError

    assert error_alerts.skipped_exception(PayApiError(400, "invalid_payment_header", "bad"))
    assert error_alerts.skipped_exception(PayApiError(409, "quote_expired", "expired"))
    assert error_alerts.skipped_exception(HTTPException(429))
    try:
        try:
            raise PayApiError(409, "quote_expired", "expired")
        except PayApiError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert error_alerts.skipped_exception(outer)
    assert not error_alerts.skipped_exception(RuntimeError("other"))


async def test_unhandled_exception_and_no_personal_data(h: Harness) -> None:
    response = await h.call(
        "GET",
        f"/v1/pay/sessions/{WALLET}?email={EMAIL}&key={API_KEY}",
        headers={"x-test-mode": "raise", "authorization": f"Bearer {API_KEY}", "x-request-id": EMAIL},
        content=json.dumps({"email": EMAIL, "wallet": WALLET}),
    )
    assert response.status_code == 500
    await h.call(
        "POST",
        "/v1/pay/sessions",
        json={"merchant_id": str(DEMO), "email": EMAIL, "settlement_address": WALLET},
    )
    assert len(h.sent) == 2
    assert h.payloads[0]["error_type"] == "CheckFailure"
    assert h.payloads[0]["route"] == "/v1/pay/sessions/{session_id}"
    for request in h.sent:
        body = request.content.decode()
        for secret in (WALLET, EMAIL, API_KEY, SECRET, str(DEMO), "?", "email", "settlement_address"):
            assert secret not in body


async def test_hourly_dedupe_carries_count(h: Harness) -> None:
    await h.call("GET", "/v1/pay/sessions/one")
    h.now += timedelta(minutes=10)
    await h.call("GET", "/v1/pay/sessions/two")
    await h.call("GET", "/v1/pay/sessions/three")
    assert [p["count"] for p in h.payloads] == [1]

    # A different error type is a separate alert.
    await h.call("GET", "/v1/pay/sessions/one", headers={"x-test-mode": "500"})
    assert len(h.sent) == 2

    # Another worker sharing Redis remains suppressed.
    other = ErrorAlerts(h.app)
    other.clock = lambda: h.now
    await other._run(
        error_alerts.AlertEvent(
            route="/v1/pay/sessions/{session_id}",
            flow="checkout",
            error_type="http_5xx_503",
            occurred=h.now,
            request_id="b" * 32,
        ),
        error_alerts.get_settings(),
    )
    assert len(h.sent) == 2

    sent_keys = await h.redis.keys("kasgate:error_alerts:*:sent:*")
    assert sent_keys
    for key in sent_keys:
        assert 0 < await h.redis.ttl(key) <= 3600
        await h.redis.delete(key)  # simulate expiry of the one hour window

    h.now += timedelta(hours=1)
    await h.call("GET", "/v1/pay/sessions/four")
    assert len(h.sent) == 3
    payload = h.payloads[-1]
    assert payload["count"] == 4
    assert payload["first_seen"] == "2026-12-31T22:10:00Z"
    assert payload["last_seen"] == "2026-12-31T23:10:00Z"


async def test_concurrent_duplicates_send_once(h: Harness) -> None:
    await asyncio.gather(*(h.call("GET", "/v1/pay/sessions/one", drain=False) for _ in range(8)))
    await h.alerts.drain()
    assert len(h.sent) == 1


async def test_daily_cap_resets_at_utc_midnight(h: Harness) -> None:
    await asyncio.gather(*(h.call("GET", f"/v1/onboarding/failure{i}", drain=False) for i in range(25)))
    await h.alerts.drain()
    assert len(h.sent) == 20

    sent_routes = {p["route"] for p in h.payloads}
    remaining = next(i for i in range(25) if f"/v1/onboarding/failure{i}" not in sent_routes)
    h.now = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    await h.call("GET", f"/v1/onboarding/failure{remaining}")
    assert len(h.sent) == 21
    assert h.payloads[-1]["count"] == 2
    assert h.payloads[-1]["first_seen"] == "2026-12-31T22:00:00Z"


async def test_signature(h: Harness) -> None:
    await h.call("GET", "/v1/pay/sessions/one")
    request = h.sent[0]
    header = request.headers["X-KasGate-Signature"]
    match = re.fullmatch(r"t=(\d+),v1=([0-9a-f]{64})", header)
    assert match
    timestamp, signature = match.groups()
    assert int(timestamp) == int(h.now.timestamp())
    expected = hmac.new(SECRET.encode(), timestamp.encode() + b"." + request.content, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(signature, expected)
    tampered = hmac.new(SECRET.encode(), timestamp.encode() + b"." + request.content + b" ", hashlib.sha256).hexdigest()
    assert not hmac.compare_digest(signature, tampered)
    assert request.method == "POST"
    assert str(request.url) == URL


@pytest.mark.parametrize("mode", ["slow", "fail", "500"])
async def test_webhook_failure_does_not_affect_response(h: Harness, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(error_alerts, "WEBHOOK_TIMEOUT_SECONDS", 0.05)
    h.mode = mode
    started = time.monotonic()
    response = await h.call("GET", "/v1/pay/sessions/one", drain=False)
    assert response.status_code == 503
    assert response.json()["error"] == "internal"
    assert time.monotonic() - started < 1
    await asyncio.wait_for(h.alerts.drain(), timeout=2)
    assert len(h.sent) == 1  # no retries
    assert (await h.call("GET", "/v1/pay/sessions/one", headers={"x-test-mode": "200"})).status_code == 200


async def test_redis_unavailable_drops_alert(h: Harness) -> None:
    class BrokenRedis:
        async def eval(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("redis down")

    h.app.state.redis = BrokenRedis()
    response = await h.call("GET", "/v1/pay/sessions/one")
    assert response.status_code == 503
    del h.app.state.redis
    response = await h.call("GET", "/v1/pay/sessions/one")
    assert response.status_code == 503
    assert h.sent == []


@pytest.mark.parametrize("network", ["kaspa:mainnet", "kaspa:testnet-10"])
@pytest.mark.parametrize("url", ["", "   "])
async def test_disabled_when_url_unset(h: Harness, network: str, url: str) -> None:
    h.configure(kaspa_network=network, kasgate_alert_webhook_url=url)
    await h.call("GET", "/v1/pay/sessions/one")
    assert h.sent == []


async def test_default_configuration_is_disabled() -> None:
    settings = get_settings()
    assert settings.kasgate_alert_webhook_url == ""
    assert not error_alerts.alerts_enabled(settings)


@pytest.mark.parametrize("network", ["kaspa:mainnet", "kaspa:testnet-10"])
async def test_explicit_url_enables_network(h: Harness, network: str) -> None:
    h.configure(kaspa_network=network)
    await h.call("GET", "/v1/pay/sessions/one")
    assert [p["network"] for p in h.payloads] == [network]


async def test_unknown_network_is_disabled(h: Harness) -> None:
    h.configure(kaspa_network="kaspa:devnet")
    await h.call("GET", "/v1/pay/sessions/one")
    assert h.sent == []


async def test_missing_secret_disables_with_startup_warning(h: Harness, caplog: pytest.LogCaptureFixture) -> None:
    h.configure(kasgate_alert_webhook_secret=SecretStr(""))
    with caplog.at_level(logging.WARNING, logger="kasgate.error_alerts"):
        async with h.app.router.lifespan_context(h.app):
            await h.call("GET", "/v1/pay/sessions/one")
    assert h.sent == []
    assert "KASGATE_ALERT_WEBHOOK_SECRET is missing" in caplog.text
    assert URL not in caplog.text


async def test_environment_settings(override_settings: Callable[..., None]) -> None:
    override_settings(
        kasgate_alert_webhook_url=URL,
        kasgate_alert_webhook_secret=SECRET,
        kasgate_alert_ignore_merchant_ids=f" {DEMO} , other ",
    )
    settings = get_settings()
    assert error_alerts.alerts_enabled(settings)
    assert settings.kaspa_network == "kaspa:testnet-10"
    assert error_alerts.ignored_merchants(settings) == {str(DEMO), "other"}
    assert SECRET not in repr(settings)
    assert URL not in repr(settings)


async def test_demo_checkout_merchant_is_ignored(h: Harness) -> None:
    h.configure(kasgate_alert_ignore_merchant_ids=str(DEMO))
    await h.redis.set("kasgate:pay:session:demo", json.dumps({"merchant_id": str(DEMO)}))
    await h.redis.set("kasgate:pay:session:real", json.dumps({"merchant_id": str(uuid.uuid4())}))
    await h.call("GET", "/v1/pay/sessions/demo")
    await h.call("POST", "/v1/pay/sessions", json={"merchant_id": str(DEMO)})
    assert h.sent == []

    # Matching is by ID only: a merchant name does not suppress alerts.
    await h.call("POST", "/v1/pay/sessions", json={"merchant_name": "Demo Store"})
    await h.call("GET", "/v1/pay/sessions/real")
    assert len(h.sent) == 2


async def test_demo_merchant_database_lookups(h: Harness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    h.configure(kasgate_alert_ignore_merchant_ids=str(DEMO))
    h.app.dependency_overrides[get_sessionmaker] = lambda: sessionmaker
    other = uuid.uuid4()
    async with sessionmaker() as db:
        db.add(Merchant(id=DEMO, display_name="Internal", api_key_hash=security.hash_api_key(API_KEY)))
        db.add(Merchant(id=other, display_name="Other", api_key_hash=security.hash_api_key("kg_" + "b" * 40)))
        await db.flush()
        link = PayLink(merchant_id=DEMO, slug="test-link", title="Test", amount_mode="custom")
        db.add(link)
        demo_setup = OnboardingSession(merchant_id=DEMO, platform="woocommerce", store_url="https://store.example.test")
        db.add(demo_setup)
        await db.commit()
        link_id = str(link.id)
        demo_setup_id = str(demo_setup.id)

    await h.call("GET", "/v1/pay/links/public/test-link")
    await h.call("GET", f"/v1/pay/links/{link_id}")
    await h.call("POST", "/v1/pay/sessions", headers={"authorization": f"Bearer {API_KEY}"}, json={})
    await h.redis.set(security.session_key("kgs_test"), str(DEMO))
    await h.call("GET", "/v1/onboarding/sessions/unknown", headers={"authorization": "Bearer kgs_test"})
    await h.call("GET", f"/v1/onboarding/sessions/{demo_setup_id}")
    assert h.sent == []

    await h.call("GET", "/v1/onboarding/sessions/unknown", headers={"authorization": "Bearer kg_" + "b" * 40})
    assert len(h.sent) == 1


async def test_real_gateway_registers_alerts(h: Harness) -> None:
    app = create_app()
    app.state.redis = h.redis
    app.state.error_alerts.clock = lambda: h.now

    async def fail() -> JSONResponse:
        raise RuntimeError("failure")

    api = APIRouter(prefix="/v1")
    nested = APIRouter(prefix="/pay/stablecoin")
    nested.add_api_route("/test-alert/{settlement_id}", fail, methods=["GET"])
    api.include_router(nested)
    app.include_router(api)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://gateway.test"
    ) as client:
        response = await client.get("/v1/pay/stablecoin/test-alert/private-id")
        await app.state.error_alerts.drain()
    assert response.status_code == 500
    assert h.payloads[0]["route"] == "/v1/pay/stablecoin/test-alert/{settlement_id}"
    assert h.payloads[0]["error_type"] == "RuntimeError"
    for route, expected in (
        ("/v1/onboarding/config", "guided_store_setup"),
        ("/v1/pay/config", "checkout"),
        ("/v1/pay/links", "pay_links"),
    ):
        assert error_alerts.flow_for(route) == expected


async def _call_link_gateway(
    monkeypatch: pytest.MonkeyPatch,
    h: Harness,
    method: str,
    template: str,
    identifier: str,
    mode: str,
) -> None:
    from app.main import iter_leaf_routes

    real = create_app()
    found = False
    for route in iter_leaf_routes(real.routes):
        path = getattr(route, "path", "")
        if path.startswith("/pay/stablecoin"):
            path = "/v1" + path
        if path == template and method in (getattr(route, "methods", None) or set()):
            found = True
    assert found, (method, template)

    app = FastAPI()
    app.state.redis = h.redis
    app.dependency_overrides.update(h.app.dependency_overrides)

    async def failing(request: Request) -> JSONResponse:
        if mode == "raise":
            raise CheckFailure(identifier)
        return JSONResponse(status_code=503, content={"error": "internal"})

    app.add_api_route(template, failing, methods=[method])
    install_error_alerts(app)
    app.state.error_alerts.clock = lambda: h.now
    path = re.sub(r"\{[^}]+\}", identifier, template)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://gateway.test"
    ) as client:
        result = await client.request(method, path)
        await app.state.error_alerts.drain()
    assert result.status_code == (500 if mode == "raise" else 503)
    assert len(h.payloads) == 1
    assert h.payloads[0]["route"] == template
    assert identifier not in json.dumps(h.payloads[0])


PUBLIC_LINK_ROUTES = [
    ("GET", "/v1/pay/links/public/{slug}"),
    ("POST", "/v1/pay/links/public/{slug}/sessions"),
]
SHARED_LINK_ROUTES = [
    ("GET", "/v1/pay/sessions/{session_id}"),
    ("POST", "/v1/pay/sessions/{session_id}/confirm"),
    ("POST", "/v1/pay/sessions/{session_id}/refresh"),
    ("POST", "/v1/pay/sessions/{session_id}/onramp"),
]


@pytest.mark.parametrize(("method", "template"), PUBLIC_LINK_ROUTES)
@pytest.mark.parametrize("mode", ["503", "raise"])
async def test_public_pay_link_routes(
    h: Harness, monkeypatch: pytest.MonkeyPatch, method: str, template: str, mode: str
) -> None:
    await _call_link_gateway(monkeypatch, h, method, template, "private-link-slug", mode)
    assert h.payloads[0]["flow"] == "pay_links"


@pytest.mark.parametrize(("method", "template"), SHARED_LINK_ROUTES)
@pytest.mark.parametrize("linked", [True, False])
async def test_shared_checkout_routes_classify_link_sessions(
    h: Harness, monkeypatch: pytest.MonkeyPatch, method: str, template: str, linked: bool
) -> None:
    session_id = "pay_" + "c" * 32
    link_id = str(uuid.uuid4())
    await h.redis.set(
        f"kasgate:pay:session:{session_id}",
        json.dumps({"merchant_id": str(DEMO), "pay_link_id": link_id if linked else None}),
    )
    await _call_link_gateway(monkeypatch, h, method, template, session_id, "503")
    assert h.payloads[0]["flow"] == ("pay_links" if linked else "checkout")
    assert link_id not in json.dumps(h.payloads[0])


async def test_linked_session_database_fallback(
    h: Harness, monkeypatch: pytest.MonkeyPatch, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    h.app.dependency_overrides[get_sessionmaker] = lambda: sessionmaker
    session_id = "pay_" + "d" * 32
    await h.redis.set(f"kasgate:pay:session:{session_id}", json.dumps({"merchant_id": str(DEMO)}))

    calls: list[Any] = []

    async def db_lookup(self: ErrorAlerts, statement: Any) -> list[Any]:
        async with sessionmaker() as db:
            await db.execute(statement)
        calls.append(statement)
        return [str(uuid.uuid4())]

    monkeypatch.setattr(ErrorAlerts, "_db_lookup", db_lookup)
    await _call_link_gateway(
        monkeypatch, h, "POST", "/v1/pay/sessions/{session_id}/confirm", session_id, "raise"
    )
    assert len(calls) == 1
    assert h.payloads[0]["flow"] == "pay_links"

    h.sent.clear()
    await _call_link_gateway(
        monkeypatch,
        h,
        "POST",
        "/v1/pay/stablecoin/settlements/{settlement_id}/payment",
        str(uuid.uuid4()),
        "503",
    )
    assert len(calls) == 2
    assert h.payloads[0]["flow"] == "pay_links"


async def test_link_lookup_failure_keeps_checkout_alert(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(self: ErrorAlerts, statement: Any) -> list[Any]:
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(ErrorAlerts, "_db_lookup", unavailable)
    await _call_link_gateway(
        monkeypatch, h, "GET", "/v1/pay/sessions/{session_id}", "pay_" + "e" * 32, "503"
    )
    assert h.payloads[0]["flow"] == "checkout"
