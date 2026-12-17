"""KasRelay P3 c2: optional endpoints.channel_price_sompi, snapshot, and public exposure."""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import channel_gateway
from app.channels import VerifiedOpen
from app.models import Channel
from tests.channel_open_support import signed
from tests.conftest import PRICE_SOMPI, Seed
from tests.test_api import USD_MICROS, bearer, endpoint_payload
from tests.test_channel_gateway import BUYER, BUYER_SECRET, CAPACITY, MERCHANT_PK, OPEN_DAA, set_endpoint_channels
from tests.test_openapi_import import body as import_body

CHEAP = 41_000_000  # 0.41 KAS: the channel increment floor (the minimum vault close), below the 0.6 KAS on-chain floor


async def _enable_channels(
    app: FastAPI, override_settings: Any, maker: async_sessionmaker[AsyncSession], slug: str
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    await set_endpoint_channels(maker, slug, True)


@pytest.mark.parametrize(
    "payload",
    [
        {"channel_price_sompi": 0},
        {"channel_price_sompi": -1},
        {"channel_price_sompi": 1},
        {"channel_price_sompi": CHEAP - 1},
        {"channel_price_sompi": PRICE_SOMPI + 1},
        {"channel_price_sompi": 2**63},
    ],
    ids=["zero", "negative", "one", "below-floor", "above-price", "above-int64"],
)
async def test_create_rejects_out_of_bounds_channel_price(
    client: httpx.AsyncClient, seeded: Seed, payload: dict[str, object]
) -> None:
    response = await client.post(
        "/v1/endpoints", json=endpoint_payload(slug="cps-bad", **payload), headers=bearer(seeded)
    )
    assert response.status_code == 422, response.text


async def test_create_accepts_channel_price_bounds(client: httpx.AsyncClient, seeded: Seed) -> None:
    one = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="cps-one", channel_price_sompi=CHEAP),
        headers=bearer(seeded),
    )
    assert one.status_code == 201, one.text
    assert one.json()["channel_price_sompi"] == CHEAP
    assert one.json()["price_sompi"] == PRICE_SOMPI
    equal = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="cps-eq", channel_price_sompi=PRICE_SOMPI),
        headers=bearer(seeded),
    )
    assert equal.status_code == 201, equal.text
    assert equal.json()["channel_price_sompi"] == PRICE_SOMPI
    omitted = await client.post("/v1/endpoints", json=endpoint_payload(slug="cps-omit"), headers=bearer(seeded))
    assert omitted.status_code == 201, omitted.text
    assert omitted.json()["channel_price_sompi"] is None


async def test_channel_price_rejected_on_usd_metered_and_prepaid_only(client: httpx.AsyncClient, seeded: Seed) -> None:
    usd = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug="cps-usd",
            price_currency="USD",
            price_usd_micros=USD_MICROS,
            channel_price_sompi=CHEAP,
        ),
        headers=bearer(seeded),
    )
    assert usd.status_code == 422, usd.text
    metered = endpoint_payload(
        slug="cps-metered",
        pricing_mode="metered",
        unit="second",
        price_per_unit_kas="1",
        max_units_per_call=2,
        channel_price_sompi=CHEAP,
    )
    metered.pop("price_sompi")
    assert (await client.post("/v1/endpoints", json=metered, headers=bearer(seeded))).status_code == 422
    prepaid = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="cps-prepaid", prepaid_only=True, channel_price_sompi=CHEAP),
        headers=bearer(seeded),
    )
    assert prepaid.status_code == 422, prepaid.text


async def test_update_sets_clears_and_rejects_incompatible_channel_price(
    client: httpx.AsyncClient, seeded: Seed
) -> None:
    created = await client.post("/v1/endpoints", json=endpoint_payload(slug="cps-patch"), headers=bearer(seeded))
    assert created.status_code == 201, created.text
    endpoint_id = created.json()["id"]
    set_ok = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"channel_price_sompi": CHEAP},
        headers=bearer(seeded),
    )
    assert set_ok.status_code == 200, set_ok.text
    assert set_ok.json()["channel_price_sompi"] == CHEAP
    # Lowering price_sompi below the stored increment is 422.
    too_low = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"price_sompi": CHEAP - 1},
        headers=bearer(seeded),
    )
    assert too_low.status_code == 422
    cleared = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"channel_price_sompi": None},
        headers=bearer(seeded),
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["channel_price_sompi"] is None
    # Re-set, then refuse to flip the endpoint to prepaid_only while it is set.
    await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"channel_price_sompi": CHEAP},
        headers=bearer(seeded),
    )
    prepaid = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"prepaid_only": True},
        headers=bearer(seeded),
    )
    assert prepaid.status_code == 422
    usd = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"price_currency": "USD", "price_usd_micros": USD_MICROS},
        headers=bearer(seeded),
    )
    assert usd.status_code == 422


async def test_quote_catalog_directory_and_402_expose_effective_increment(
    client: httpx.AsyncClient,
    app: FastAPI,
    override_settings: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    seeded: Seed,
) -> None:
    created = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug="cps-public",
            channel_price_sompi=CHEAP,
            channels_enabled=True,
            is_public_listed=True,
        ),
        headers=bearer(seeded),
    )
    assert created.status_code == 201, created.text
    await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")
    # Not eligible while CHANNELS_ENABLED is off: public fields are null, CRUD still shows the stored value.
    quote = await client.get("/v1/quote/cps-public")
    assert quote.status_code == 200, quote.text
    assert int(quote.json()["amount"]) == PRICE_SOMPI
    assert quote.json()["channel_price_sompi"] is None
    catalog = await client.get("/v1/catalog/cps-public")
    assert catalog.status_code == 200
    assert catalog.json()["price_sompi"] == PRICE_SOMPI
    assert catalog.json()["channel_price_sompi"] is None
    directory = await client.get("/v1/directory")
    by_slug = {row["slug"]: row for row in directory.json()["endpoints"]}
    assert by_slug["cps-public"]["channel_price_sompi"] is None
    assert created.json()["channel_price_sompi"] == CHEAP

    await _enable_channels(app, override_settings, sessionmaker, "cps-public")
    await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")
    # Eligible: public surfaces show the effective increment; the kaspa-exact amount stays price_sompi.
    quote = await client.get("/v1/quote/cps-public")
    assert quote.status_code == 200, quote.text
    assert int(quote.json()["amount"]) == PRICE_SOMPI
    assert quote.json()["channel_price_sompi"] == CHEAP
    catalog = await client.get("/v1/catalog/cps-public")
    assert catalog.json()["channel_price_sompi"] == CHEAP
    well_known = await client.get("/.well-known/x402")
    items = {row["slug"]: row for row in well_known.json()["items"]}
    assert items["cps-public"]["channel_price_sompi"] == CHEAP
    directory = await client.get("/v1/directory")
    by_slug = {row["slug"]: row for row in directory.json()["endpoints"]}
    assert by_slug["cps-public"]["channel_price_sompi"] == CHEAP
    offer = await client.get("/p/cps-public")
    assert offer.status_code == 402, offer.text
    channel_entry = next(e for e in offer.json()["accepts"] if e.get("scheme") == "kasgate-channel-v1")
    assert channel_entry["price_sompi"] == CHEAP
    exact = next(e for e in offer.json()["accepts"] if e.get("scheme") == "kaspa-exact-v1")
    assert int(exact["amount"]) == PRICE_SOMPI
    params = await client.get("/v1/channels/params", params={"slug": "cps-public"})
    assert params.status_code == 200, params.text
    assert params.json()["price_sompi"] == CHEAP

    # When the stored field is null, the effective increment is price_sompi.
    fallback = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="cps-fallback", channels_enabled=True, is_public_listed=True),
        headers=bearer(seeded),
    )
    assert fallback.status_code == 201
    await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")
    quote = await client.get("/v1/quote/cps-fallback")
    assert quote.json()["channel_price_sompi"] == PRICE_SOMPI
    catalog = await client.get("/v1/catalog/cps-fallback")
    assert catalog.json()["channel_price_sompi"] == PRICE_SOMPI


async def test_open_snapshots_increment_and_update_leaves_open_channel(
    client: httpx.AsyncClient,
    app: FastAPI,
    override_settings: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="cps-open", channel_price_sompi=CHEAP, channels_enabled=True),
        headers=bearer(seeded),
    )
    assert created.status_code == 201, created.text
    endpoint_id = created.json()["id"]
    await _enable_channels(app, override_settings, sessionmaker, "cps-open")

    async def fake_verify_open(node: Any, lookup: Any, params: Any, body: Any) -> VerifiedOpen:
        return VerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    first = await client.post(
        "/v1/channels",
        json=signed(
            {
                "slug": "cps-open",
                "funding_txid": "aa" * 32,
                "output_index": 0,
                "buyer_pubkey": BUYER,
                "capacity_sompi": CAPACITY,
            },
            BUYER_SECRET,
        ),
    )
    assert first.status_code == 201, first.text
    first_id = first.json()["channel_id"]
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == first_id))).scalar_one()
        assert row.price_sompi == CHEAP

    updated = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"channel_price_sompi": CHEAP * 2},
        headers=bearer(seeded),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["channel_price_sompi"] == CHEAP * 2
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == first_id))).scalar_one()
        assert row.price_sompi == CHEAP
    # New opens and public surfaces pick up the updated increment.
    params = await client.get("/v1/channels/params", params={"slug": "cps-open"})
    assert params.json()["price_sompi"] == CHEAP * 2
    second = await client.post(
        "/v1/channels",
        json=signed(
            {
                "slug": "cps-open",
                "funding_txid": "bb" * 32,
                "output_index": 0,
                "buyer_pubkey": BUYER,
                "capacity_sompi": CAPACITY,
            },
            BUYER_SECRET,
        ),
    )
    assert second.status_code == 201, second.text
    second_id = second.json()["channel_id"]
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == second_id))).scalar_one()
        assert row.price_sompi == CHEAP * 2

    cleared = await client.patch(
        f"/v1/endpoints/{endpoint_id}",
        json={"channel_price_sompi": None},
        headers=bearer(seeded),
    )
    assert cleared.status_code == 200
    assert cleared.json()["channel_price_sompi"] is None
    async with sessionmaker() as session:
        first_row = (await session.execute(select(Channel).where(Channel.covenant_id == first_id))).scalar_one()
        second_row = (await session.execute(select(Channel).where(Channel.covenant_id == second_id))).scalar_one()
        assert first_row.price_sompi == CHEAP
        assert second_row.price_sompi == CHEAP * 2
    params = await client.get("/v1/channels/params", params={"slug": "cps-open"})
    assert params.json()["price_sompi"] == PRICE_SOMPI
    third = await client.post(
        "/v1/channels",
        json=signed(
            {
                "slug": "cps-open",
                "funding_txid": "cc" * 32,
                "output_index": 0,
                "buyer_pubkey": BUYER,
                "capacity_sompi": CAPACITY,
            },
            BUYER_SECRET,
        ),
    )
    assert third.status_code == 201, third.text
    async with sessionmaker() as session:
        row = (
            await session.execute(select(Channel).where(Channel.covenant_id == third.json()["channel_id"]))
        ).scalar_one()
        assert row.price_sompi == PRICE_SOMPI


async def test_openapi_import_ignores_channel_price_sompi(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.post(
        "/v1/endpoints/import",
        json=import_body(
            "create",
            channel_price_sompi=CHEAP,
            selections=[{"method": "GET", "path": "/pets", "channel_price_sompi": CHEAP}],
        ),
        headers=bearer(seeded),
    )
    assert response.status_code == 201, response.text
    row = response.json()["created"][0]
    assert row["channel_price_sompi"] is None
    fetched = await client.get(f"/v1/endpoints/{row['id']}", headers=bearer(seeded))
    assert fetched.json()["channel_price_sompi"] is None
