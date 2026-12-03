"""kasgate-reputation-v1: catalog models and discover(min_score=...). Offline."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import PAYER_KEY, static_utxos
from kasgate_client import (
    CatalogEndpoint,
    ConfigurationError,
    KasGateClient,
    Reputation,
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
