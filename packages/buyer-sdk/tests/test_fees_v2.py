"""Fee schedule v2 in the Python SDK: the explicit X-KasGate-Fee-Version: 2 opt-in, fail-closed validation of the
advertised feeBps (0..150), the legacy 150 bps fallback on testnet-10, mainnet v2-only, and < 20 KAS vault routing."""

from __future__ import annotations

from typing import Any

import httpx
import kasgate_client as sdk
import pytest
from conftest import (
    MERCHANT_KEY,
    PRICE,
    TREASURY_KEY,
    FakeGateway,
    address_of,
    challenge,
)
from kasgate_client.challenge import advertised_fee_bps, validate_challenge
from kasgate_client.exceptions import InsufficientPrepaidBalanceError

V2_EXTRA = {"feeVersion": 2, "feeBps": 100}


def v2_challenge(price: int = PRICE, bps: int = 100, **overrides: Any) -> sdk.PaymentRequired:
    fee = max(-(-price * bps // 10_000), 20_000_000)
    return challenge(price, fee_amount=fee, extra={"feeVersion": 2, "feeBps": bps}, **overrides)


def test_constants() -> None:
    assert sdk.HEADER_FEE_VERSION == "X-KasGate-Fee-Version"
    assert (sdk.FEE_VERSION, sdk.FEE_BPS_V2, sdk.FEE_BPS_V1) == (2, 100, 150)
    assert sdk.DIRECT_L1_MIN_SOMPI == 2_000_000_000
    assert sdk.MIN_VAULT_CLOSE_SOMPI == 41_000_000


def test_v2_challenge_validates_at_the_advertised_100_bps() -> None:
    price = 10_000_000_000
    merchant, fee = validate_challenge(v2_challenge(price), network="kaspa:testnet-10", cap_sompi=10**12)
    assert (merchant, fee) == (9_900_000_000, 100_000_000)


def test_v1_legacy_challenge_still_validates_at_150_bps_on_testnet() -> None:
    offer = challenge(10_000_000_000)
    assert advertised_fee_bps(offer, "kaspa:testnet-10") == 150
    assert validate_challenge(offer, network="kaspa:testnet-10", cap_sompi=10**12)[1] == 150_000_000


def test_v2_terms_paid_at_the_v1_rate_are_refused() -> None:
    offer = challenge(10_000_000_000, fee_amount=150_000_000, extra=V2_EXTRA)
    with pytest.raises(sdk.FeeSplitMismatchError):
        validate_challenge(offer, network="kaspa:testnet-10", cap_sompi=10**12)


@pytest.mark.parametrize("bps", [151, 1_000, -1, "100", 1.0, True, None])
def test_out_of_range_or_malformed_fee_bps_fails_closed(bps: Any) -> None:
    offer = challenge(10_000_000_000, fee_amount=100_000_000, extra={"feeVersion": 2, "feeBps": bps})
    with pytest.raises(sdk.InvalidChallengeError):
        validate_challenge(offer, network="kaspa:testnet-10", cap_sompi=10**12)


@pytest.mark.parametrize("version", [1, 3, "2", True])
def test_unknown_fee_version_is_refused(version: Any) -> None:
    offer = challenge(10_000_000_000, fee_amount=100_000_000, extra={"feeVersion": version, "feeBps": 100})
    with pytest.raises(sdk.InvalidChallengeError):
        validate_challenge(offer, network="kaspa:testnet-10", cap_sompi=10**12)


def test_fee_bps_without_fee_version_is_refused() -> None:
    offer = challenge(10_000_000_000, fee_amount=100_000_000, extra={"feeBps": 100})
    with pytest.raises(sdk.FeeSplitMismatchError):
        validate_challenge(offer, network="kaspa:testnet-10", cap_sompi=10**12)


def test_zero_fee_bps_is_bounded_by_the_minimum_output() -> None:
    offer = v2_challenge(10_000_000_000, bps=0)
    assert validate_challenge(offer, network="kaspa:testnet-10", cap_sompi=10**12)[1] == 20_000_000


def test_mainnet_is_v2_only() -> None:
    main = {
        "network": "kaspa:mainnet",
        "pay_to": address_of(MERCHANT_KEY, "mainnet"),
        "fee_to": address_of(TREASURY_KEY, "mainnet"),
    }
    with pytest.raises(sdk.ProtocolMismatchError, match="fee version 2"):
        validate_challenge(challenge(PRICE, **main), network="kaspa:mainnet", cap_sompi=10**12)
    assert validate_challenge(v2_challenge(PRICE, **main), network="kaspa:mainnet", cap_sompi=10**12)[1] == 20_000_000


async def test_client_sends_the_fee_version_header_on_probe_and_paid_retry(make_client) -> None:
    gw = FakeGateway(required=v2_challenge())
    client = make_client(gw)
    response = await client.get("http://gateway.test/p/weather")
    assert response.status_code == 200
    assert len(gw.requests) == 2
    assert all(request.headers.get("X-KasGate-Fee-Version") == "2" for request in gw.requests)
    [paid] = gw.signatures
    outputs = paid["tx"].outputs
    assert outputs[0].value == PRICE - 20_000_000 and outputs[1].value == 20_000_000  # 1.0 % below 20 KAS = 0.2 KAS
    assert sdk.receipt_of(response) is not None


async def test_client_still_pays_a_legacy_v1_challenge(make_client) -> None:
    gw = FakeGateway()  # a gateway that ignores the header: legacy 150 bps terms
    client = make_client(gw)
    response = await client.get("http://gateway.test/p/weather")
    assert response.status_code == 200
    assert gw.requests[0].headers["X-KasGate-Fee-Version"] == "2"
    [paid] = gw.signatures
    assert paid["tx"].outputs[1].value == max(-(-PRICE * 150 // 10_000), 20_000_000)


async def test_sub_20_kas_call_routes_through_a_known_prepaid_balance(make_client, monkeypatch) -> None:
    gw = FakeGateway(required=v2_challenge())
    client = make_client(gw)
    calls: list[str] = []

    async def fake_prepaid(method: str, url: Any, cap: int, kwargs: dict[str, Any], sealed: Any) -> httpx.Response:
        calls.append(str(url))
        return httpx.Response(200, json={"via": "prepaid"})

    monkeypatch.setattr(client, "_prepaid_call", fake_prepaid)
    client._prepaid_known.add("http://gateway.test|weather")
    response = await client.get("http://gateway.test/p/weather")
    assert response.json() == {"via": "prepaid"}
    assert calls == ["http://gateway.test/p/weather"]
    assert gw.signatures == []  # nothing paid on L1


async def test_no_known_balance_or_20_kas_and_up_pays_direct_l1(make_client, monkeypatch) -> None:
    async def never(*args: Any, **kwargs: Any) -> httpx.Response:
        raise AssertionError("prepaid must not be tried")

    gw = FakeGateway(required=v2_challenge())
    client = make_client(gw)
    monkeypatch.setattr(client, "_prepaid_call", never)
    assert (await client.get("http://gateway.test/p/weather")).status_code == 200  # no known balance

    big = 2_000_000_000
    gw2 = FakeGateway(required=v2_challenge(big))
    client2 = make_client(gw2, max_price_sompi=10**12)
    monkeypatch.setattr(client2, "_prepaid_call", never)
    client2._prepaid_known.add("http://gateway.test|weather")
    assert (await client2.get("http://gateway.test/p/weather")).status_code == 200
    assert len(gw2.signatures) == 1


async def test_insufficient_prepaid_balance_falls_back_to_l1_and_forgets_the_balance(make_client, monkeypatch) -> None:
    async def empty(*args: Any, **kwargs: Any) -> httpx.Response:
        raise InsufficientPrepaidBalanceError(402, "insufficient_balance", "empty", httpx.Response(402))

    gw = FakeGateway(required=v2_challenge())
    client = make_client(gw)
    monkeypatch.setattr(client, "_prepaid_call", empty)
    client._prepaid_known.add("http://gateway.test|weather")
    assert (await client.get("http://gateway.test/p/weather")).status_code == 200
    assert len(gw.signatures) == 1
    assert "http://gateway.test|weather" not in client._prepaid_known


async def test_auto_vault_route_can_be_turned_off(make_client, monkeypatch) -> None:
    async def never(*args: Any, **kwargs: Any) -> httpx.Response:
        raise AssertionError("prepaid must not be tried")

    gw = FakeGateway(required=v2_challenge())
    client = make_client(gw, auto_vault_route=False)
    monkeypatch.setattr(client, "_prepaid_call", never)
    client._prepaid_known.add("http://gateway.test|weather")
    assert (await client.get("http://gateway.test/p/weather")).status_code == 200

