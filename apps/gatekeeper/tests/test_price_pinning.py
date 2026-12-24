"""Unit and API tests for GateKeeper buyer expected-price pinning (409 / 400 fail-closed)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.price_pinning import (
    HEADER_EXPECTED_PRICE_SOMPI,
    HEADER_MAX_DRIFT_BPS,
    HEADER_MAX_PRICE_SOMPI,
    InvalidPricePinError,
    PriceDriftExceededError,
    parse_price_pin_headers,
)
from gatekeeper.router import (
    Candidate,
    PaymentMode,
    RouteRequest,
    SmartRouter,
    TransportResponse,
)

ORIGIN_TOKEN = "test-origin-token-1234567890-abcdef123456"


@dataclass(frozen=True)
class FakeReservation:
    reservation_id: str


class FakeGuard:
    def __init__(self) -> None:
        self.reserved = 0

    def reserve(self, amount_sompi: int, *, memo: str = "") -> FakeReservation:
        self.reserved += 1
        return FakeReservation("res-1")

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object:
        return None

    def release(self, reservation_id: str) -> None:
        return None


class FakeTransport:
    def __init__(self) -> None:
        self.sent = 0

    async def send(
        self,
        candidate: Candidate,
        mode: PaymentMode,
        amount_sompi: int,
        request: RouteRequest,
    ) -> TransportResponse:
        self.sent += 1
        body = json.dumps({"ok": True}).encode()
        return TransportResponse(status_code=200, body=body)


def _cand(price_sompi: int = 200_000) -> Candidate:
    return Candidate(
        provider_url="https://provider.test",
        kind="paid_402",
        healthy=True,
        price_sompi=price_sompi,
        latency_ms=25.0,
        on_chain_available=True,
    )


def test_parse_price_pin_headers_valid_and_invalid() -> None:
    pin = parse_price_pin_headers(
        {
            HEADER_EXPECTED_PRICE_SOMPI: "100000",
            HEADER_MAX_DRIFT_BPS: "500",
            HEADER_MAX_PRICE_SOMPI: "120000",
        }
    )
    assert pin is not None
    assert pin.max_allowed_price_sompi() == 105_000

    for bad in (
        {HEADER_EXPECTED_PRICE_SOMPI: "0"},
        {HEADER_EXPECTED_PRICE_SOMPI: "-5"},
        {HEADER_EXPECTED_PRICE_SOMPI: "10.5"},
        {HEADER_MAX_DRIFT_BPS: "100"},
        {HEADER_EXPECTED_PRICE_SOMPI: "1000", HEADER_MAX_DRIFT_BPS: "999999"},
    ):
        with pytest.raises(InvalidPricePinError):
            parse_price_pin_headers(bad)


def test_smart_router_fails_closed_on_price_drift_before_reserving_spend() -> None:
    guard = FakeGuard()
    transport = FakeTransport()
    router = SmartRouter(guard, transport, max_spend_per_call_sompi=1_000_000)
    req = RouteRequest(expected_price_sompi=100_000, max_drift_bps=500)

    with pytest.raises(PriceDriftExceededError) as exc_info:
        asyncio.run(router.route(req, [_cand(200_000)]))

    assert exc_info.value.quoted_price_sompi == 200_000
    assert exc_info.value.max_allowed_price_sompi == 105_000
    assert guard.reserved == 0
    assert transport.sent == 0


def test_gatekeeper_route_endpoint_enforces_price_pin_headers_409_and_400() -> None:
    guard = FakeGuard()
    transport = FakeTransport()
    smart = SmartRouter(guard, transport, max_spend_per_call_sompi=1_000_000)

    class Adapter:
        async def route(self, req: Any) -> Any:
            return await smart.route(RouteRequest.model_validate(req.model_dump()), [_cand(200_000)])

    cfg = GateKeeperApiSettings(origin_token=ORIGIN_TOKEN)
    app = create_app(settings=cfg, router=Adapter())
    client = TestClient(app)
    auth = {ORIGIN_TOKEN_HEADER: ORIGIN_TOKEN}

    r400 = client.post(
        "/v1/gatekeeper/route",
        json={},
        headers={**auth, HEADER_EXPECTED_PRICE_SOMPI: "-10"},
    )
    assert r400.status_code == 400
    assert r400.json()["code"] == "invalid_price_pin"

    r409 = client.post(
        "/v1/gatekeeper/route",
        json={},
        headers={**auth, HEADER_EXPECTED_PRICE_SOMPI: "100000", HEADER_MAX_DRIFT_BPS: "500"},
    )
    assert r409.status_code == 409
    body = r409.json()
    assert body["code"] == "price_drift_exceeded"
    assert body["quoted_price_sompi"] == 200_000
    assert body["max_allowed_price_sompi"] == 105_000
    assert guard.reserved == 0
    assert transport.sent == 0

    r200 = client.post(
        "/v1/gatekeeper/route",
        json={},
        headers={**auth, HEADER_EXPECTED_PRICE_SOMPI: "200000"},
    )
    assert r200.status_code == 200
    assert guard.reserved == 1
