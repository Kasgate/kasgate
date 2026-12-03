"""kasgate-reputation-v1: catalog models and discover(min_score=...). Offline."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import PAYER_KEY, static_utxos
from kasgate_client import (
    CatalogEndpoint,
    CatalogPage,
    ConfigurationError,
    KasGateClient,
    Reputation,
    SellerInfo,
)
from pydantic import ValidationError

UPDATED = "2026-12-03T09:00:00.000Z"
CHEAP = 60_000_000

BASE_ITEM = {
    "slug": "placeholder",
    "name": "Name",
    "description": "desc",
    "methods": ["GET"],
    "price_sompi": CHEAP,
    "network": "kaspa:testnet-10",
    "schemes": ["kaspa-exact-v1"],
    "paid_url": "http://gateway.test/p/placeholder",
    "input_schema": None,
}


def reputation(score: int | None, **overrides: Any) -> dict[str, Any]:
    body = {
        "score": score,
        "success_rate": None if score is None else 0.95,
        "paid_calls_30d": 0 if score is None else 40,
        "distinct_payers_30d": 0 if score is None else 8,
        "tenure_days": 0 if score is None else 30,
        "updated_at": UPDATED,
    }
    body.update(overrides)
    return body


def item(
    slug: str, score: int | None, *, include_reputation: bool = True
) -> dict[str, Any]:
    payload = {
        **BASE_ITEM,
        "slug": slug,
        "name": slug,
        "paid_url": f"http://gateway.test/p/{slug}",
    }
    if include_reputation:
        payload["reputation"] = reputation(score)
    return payload


ITEMS = [
    item("high", 90),
    item("exact", 50),
    item("low", 49),
    item("newbie", None),
    item("missing", None, include_reputation=False),
]


def page_payload(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "catalog_version": 1,
        "x402_version": 2,
        "scheme": "kaspa-exact-v1",
        "asset": "KAS",
        "network": "kaspa:testnet-10",
        "gateway_base_url": "http://gateway.test",
        "items": items,
        "next_cursor": None,
        "limit": 50,
    }


class CatalogGateway:
    """Old-style catalog: records min_score but does not filter (client must)."""

    def __init__(self) -> None:
        self.calls: list[httpx.URL] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url)
        if request.url.path != "/v1/catalog":
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json=page_payload(ITEMS))


def client_for(gw: CatalogGateway) -> KasGateClient:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(gw), base_url="http://gateway.test"
    )
    return KasGateClient(PAYER_KEY, utxo_provider=static_utxos([]), http_client=http)


def test_reputation_null_score_is_a_new_seller() -> None:
    parsed = Reputation.model_validate(reputation(None))
    assert parsed.score is None
    assert parsed.paid_calls_30d == 0


def test_reputation_rejects_out_of_range_score() -> None:
    with pytest.raises(ValidationError):
        Reputation.model_validate(reputation(101))
    with pytest.raises(ValidationError):
        Reputation.model_validate(reputation(-1))


def test_catalog_endpoint_accepts_optional_reputation() -> None:
    with_rep = CatalogEndpoint.model_validate(item("high", 90))
    assert with_rep.reputation is not None and with_rep.reputation.score == 90
    without = CatalogEndpoint.model_validate(
        item("missing", None, include_reputation=False)
    )
    assert without.reputation is None


async def test_discover_min_score_includes_above_and_equal_excludes_below_and_null() -> (
    None
):
    gw = CatalogGateway()
    client = client_for(gw)
    found = await client.discover("http://gateway.test", min_score=50)
    assert [entry.slug for entry in found.items] == ["high", "exact"]
    assert gw.calls and gw.calls[0].params.get("min_score") == "50"


async def test_discover_without_min_score_includes_null_and_missing() -> None:
    gw = CatalogGateway()
    client = client_for(gw)
    found = await client.discover("http://gateway.test")
    assert [entry.slug for entry in found.items] == [
        "high",
        "exact",
        "low",
        "newbie",
        "missing",
    ]
    assert "min_score" not in gw.calls[0].params


async def test_discover_rejects_invalid_min_score() -> None:
    gw = CatalogGateway()
    client = client_for(gw)
    for bad in (101, -1, 50.5, True, "60"):
        with pytest.raises(
            ConfigurationError, match="min_score must be an integer from 0 to 100"
        ):
            await client.discover("http://gateway.test", min_score=bad)  # type: ignore[arg-type]
    assert gw.calls == []


def test_success_rate_is_a_fraction_or_null() -> None:
    assert (
        Reputation.model_validate(reputation(80, success_rate=0.0)).success_rate == 0.0
    )
    assert (
        Reputation.model_validate(reputation(80, success_rate=1.0)).success_rate == 1.0
    )
    assert (
        Reputation.model_validate(reputation(80, success_rate=0.5)).success_rate == 0.5
    )
    assert (
        Reputation.model_validate(reputation(None, success_rate=None)).success_rate
        is None
    )
    for bad in (-0.01, 1.01):
        with pytest.raises(ValidationError):
            Reputation.model_validate(reputation(80, success_rate=bad))


def test_parses_gateway_pr30_catalog_payload_and_ignores_unknown_fields() -> None:
    """Shape taken from gateway PR #30 CatalogEndpoint / CatalogPage (head a303c04)."""
    scored = reputation(
        72, success_rate=1.0, paid_calls_30d=20, distinct_payers_30d=5, tenure_days=12
    )
    payload = {
        "catalog_version": 1,
        "x402_version": 2,
        "scheme": "kaspa-exact-v1",
        "asset": "KAS",
        "network": "kaspa:testnet-10",
        "gateway_base_url": "http://gateway.test",
        "items": [
            {
                "slug": "weather",
                "name": "Weather",
                "description": "forecasts",
                "category": "dev-tools",
                "agent_roles": ["coding", "data"],
                "pricing_mode": "flat",
                "unit": None,
                "price_per_unit_kas": None,
                "max_units_per_call": None,
                "methods": ["GET"],
                "price_currency": "KAS",
                "price_sompi": CHEAP,
                "price_kas": "0.6",
                "price_usd_micros": None,
                "price_usd": None,
                "network": "kaspa:testnet-10",
                "schemes": ["kaspa-exact-v1"],
                "paid_url": "http://gateway.test/p/weather",
                "input_schema": None,
                "prepaid_only": False,
                "free_trial_calls": 0,
                "reputation": scored,
                "seller": {"display_name": "Acme", "reputation": scored},
                "upstream_url": "https://secret.example",
            }
        ],
        "next_cursor": None,
        "limit": 50,
        "receipt_signing_pubkey": "ab" * 32,
        "receipt_signing_pubkeys": [],
        "treasury": "hidden",
    }
    page = CatalogPage.model_validate(payload)
    assert page.limit == 50
    assert not hasattr(page, "treasury")
    assert not hasattr(page, "receipt_signing_pubkey")
    item = page.items[0]
    assert item.category == "dev-tools"
    assert item.agent_roles == ["coding", "data"]
    assert item.reputation is not None and item.reputation.score == 72
    assert item.reputation.success_rate == 1.0
    assert item.seller is not None
    assert item.seller.display_name == "Acme"
    assert item.seller.reputation.score == 72
    assert isinstance(item.seller, SellerInfo)
    assert not hasattr(item, "upstream_url")
    assert not hasattr(item, "pricing_mode")
    assert not hasattr(item, "prepaid_only")
