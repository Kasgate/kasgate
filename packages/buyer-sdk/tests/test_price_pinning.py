"""Tests for buyer-sdk expected-price pinning headers, validation, and 409 fail-closed handling."""

from __future__ import annotations

import httpx
import pytest
from conftest import PAYER_KEY

from kasgate_client import ConfigurationError, KasGateClient, PriceDriftExceededError
from kasgate_client.constants import (
    HEADER_EXPECTED_PRICE_SOMPI,
    HEADER_MAX_DRIFT_BPS,
    HEADER_MAX_PRICE_SOMPI,
)


async def test_price_pin_headers_sent_and_409_raises_without_paying() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(
            409,
            json={
                "error": "price_drift_exceeded",
                "code": "price_drift_exceeded",
                "message": "quoted endpoint price exceeds buyer price pin",
                "quoted_price_sompi": 200_000_000,
                "expected_price_sompi": 100_000_000,
                "max_allowed_price_sompi": 105_000_000,
            },
        )

    transport = httpx.MockTransport(handler)
    async with KasGateClient(
        PAYER_KEY, http_client=httpx.AsyncClient(transport=transport)
    ) as client:
        with pytest.raises(PriceDriftExceededError) as exc_info:
            await client.get(
                "https://gateway.test/p/demo",
                expected_price_sompi=100_000_000,
                max_drift_bps=500,
                max_price_sompi=120_000_000,
            )

    assert len(seen_headers) == 1
    assert seen_headers[0][HEADER_EXPECTED_PRICE_SOMPI] == "100000000"
    assert seen_headers[0][HEADER_MAX_DRIFT_BPS] == "500"
    assert seen_headers[0][HEADER_MAX_PRICE_SOMPI] == "120000000"
    assert exc_info.value.quoted_price_sompi == 200_000_000
    assert exc_info.value.expected_price_sompi == 100_000_000
    assert exc_info.value.max_allowed_price_sompi == 105_000_000


async def test_price_pin_rejects_invalid_values_fail_closed() -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(200))
    async with KasGateClient(
        PAYER_KEY, http_client=httpx.AsyncClient(transport=transport)
    ) as client:
        for bad_kwargs in (
            {"expected_price_sompi": 0},
            {"expected_price_sompi": -100},
            {"expected_price_sompi": True},
            {"expected_price_sompi": 1.5},
            {"max_drift_bps": 100},
            {"expected_price_sompi": 100, "max_drift_bps": -1},
            {"max_price_sompi": 0},
        ):
            with pytest.raises(ConfigurationError):
                await client.get("https://gateway.test/p/demo", **bad_kwargs)


async def test_paid_retry_409_price_drift_raises_drift_error_without_quarantine() -> (
    None
):
    from conftest import FakeGateway, make_utxo

    import kasgate_client as sdk

    drift_body = {
        "error": "price_drift_exceeded",
        "code": "price_drift_exceeded",
        "message": "quoted endpoint price exceeds buyer price pin",
        "quoted_price_sompi": 200_000_000,
        "expected_price_sompi": 100_000_000,
        "max_allowed_price_sompi": 100_000_000,
    }
    for body in (drift_body, {"detail": drift_body}):
        gateway = FakeGateway()
        gateway.paid_handler = lambda _r, _p, body=body: httpx.Response(409, json=body)
        provider_utxos = [make_utxo(0, 100 * 100_000_000)]
        async with KasGateClient(
            PAYER_KEY,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(gateway), base_url="http://gateway.test"
            ),
            utxo_provider=_static(provider_utxos),
        ) as client:
            with pytest.raises(PriceDriftExceededError) as exc_info:
                await client.get("/p/demo", expected_price_sompi=100_000_000)
            assert not isinstance(exc_info.value, sdk.PaymentReplayedError)
            assert exc_info.value.quoted_price_sompi == 200_000_000
            assert len(gateway.signatures) == 1
            # The gateway rejected before settlement, so the inputs must stay spendable.
            gateway.paid_handler = None
            spent_before = dict(client._ledger._spent)
            assert spent_before == {}


def _static(entries):
    async def provider(_address: str):
        return [dict(e) for e in entries]

    return provider
