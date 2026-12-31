"""Discovery price currency, unique payment protocols, and the gateway favicon."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import openapi_discovery
from app.models import PriceCurrency
from tests.conftest import OTHER_ADDRESS, PAYER_ADDRESS, seed_endpoint


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    openapi_discovery.clear_discovery_cache()
    yield
    openapi_discovery.clear_discovery_cache()


async def test_discovery_marks_kas_prices_as_kas(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="fixed-kas", methods=["GET"], price_sompi=2_000_000_000)
    await seed_endpoint(
        sessionmaker, slug="metered-kas", methods=["GET"], price_sompi=60_000_000, address=PAYER_ADDRESS
    )
    await seed_endpoint(
        sessionmaker,
        slug="usd-listed",
        methods=["GET"],
        price_currency=PriceCurrency.USD,
        price_usd_micros=10_000,
        address=OTHER_ADDRESS,
    )
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    fixed = paths["/p/fixed-kas"]["get"]["x-payment-info"]
    assert fixed["price"] == {"mode": "fixed", "currency": "KAS", "amount": "20"}
    assert paths["/p/usd-listed"]["get"]["x-payment-info"]["price"] == {"mode": "dynamic", "currency": "KAS"}
    metered = openapi_discovery.ListedEndpoint(
        slug="metered-kas",
        name="Metered KAS",
        description=None,
        allowed_methods=("GET",),
        price_currency="KAS",
        price_sompi=60_000_000,
        prepaid_only=False,
        pricing_mode="metered",
    )
    assert openapi_discovery.payment_info(metered)["price"] == {"mode": "dynamic", "currency": "KAS"}

    for url, key in (("/.well-known/x402", "items"), ("/v1/catalog", "items"), ("/v1/directory", "endpoints")):
        listing = await client.get(url)
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["asset"] == "KAS"
        entries = {entry["slug"]: entry for entry in body[key]}
        for slug in ("fixed-kas", "metered-kas"):
            assert entries[slug]["price_currency"] == "KAS"
        assert entries["fixed-kas"]["price_sompi"] == 2_000_000_000
        assert entries["usd-listed"]["price_currency"] == "USD"

    detail = await client.get("/v1/catalog/fixed-kas")
    assert detail.status_code == 200
    assert detail.json()["price_currency"] == "KAS"


async def test_discovery_lists_each_protocol_once_and_keeps_all_offers(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="regular", methods=["GET", "POST"], price_sompi=60_000_000)
    await seed_endpoint(
        sessionmaker,
        slug="prepaid",
        methods=["GET"],
        price_sompi=60_000_000,
        prepaid_only=True,
        address=PAYER_ADDRESS,
    )
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    for method in ("get", "post"):
        info = paths["/p/regular"][method]["x-payment-info"]
        assert info["protocols"] == [
            {"mpp": {"method": "kaspa", "intent": "charge", "currency": "KAS"}},
            {"x402": {}},
        ]
        assert [offer["intent"] for offer in info["offers"]] == ["charge", "session"]
    prepaid = paths["/p/prepaid"]["get"]["x-payment-info"]
    assert prepaid["protocols"] == [{"mpp": {"method": "kaspa", "intent": "session", "currency": "KAS"}}]


def test_protocol_deduplication_preserves_order() -> None:
    charge = {"mpp": {"method": "kaspa", "intent": "charge", "currency": "KAS"}}
    session = {"mpp": {"method": "kaspa", "intent": "session", "currency": "KAS"}}
    x402: dict[str, Any] = {"x402": {}}
    original = [charge, x402, session, {"x402": {}}]
    assert openapi_discovery._unique_protocols(original) == [charge, x402]
    assert len(original) == 4


BRAND_ICONS = [
    path.read_bytes()
    for path in (
        openapi_discovery.FAVICON_PATH,
        Path(__file__).resolve().parents[2] / "web" / "public" / "favicon.ico",
    )
    if path.exists()
]


async def test_favicon_serves_existing_brand_icon(client: httpx.AsyncClient) -> None:
    response = await client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/")
    assert BRAND_ICONS
    for icon in BRAND_ICONS:
        assert response.content == icon
    assert response.content[:4] == b"\x00\x00\x01\x00"

    head = await client.head("/favicon.ico")
    assert head.status_code == 200
    assert head.headers["content-type"] == response.headers["content-type"]
    assert head.headers["content-length"] == str(len(response.content))
    assert head.content == b""

    document = (await client.get("/openapi.json")).json()
    assert "/favicon.ico" not in document["paths"]
