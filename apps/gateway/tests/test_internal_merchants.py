"""Internal or test merchants are left out of public merchant counts, but otherwise unchanged."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Endpoint, Merchant, PayLink, PayOrder
from app.security import generate_api_key, hash_api_key
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, PAYER_ADDRESS

PROFILE: dict[str, Any] = {
    "opted_in": True,
    "business_name": "Blue Lagoon Coffee",
    "channel_type": "online_store",
    "website_url": "https://bluelagoon.example.com",
    "category": "food-and-drink",
    "short_description": "Specialty coffee roasted daily and shipped worldwide.",
}


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def make_merchant(
    maker: async_sessionmaker[AsyncSession], *, address: str | None = None
) -> tuple[uuid.UUID, str]:
    key = generate_api_key()
    merchant = Merchant(
        display_name="Shop",
        kaspa_address=address,
        api_key_hash=hash_api_key(key),
        email=f"{uuid.uuid4().hex}@example.com",
        email_verified_at=datetime.now(UTC),
    )
    async with maker() as session:
        session.add(merchant)
        await session.commit()
        return merchant.id, key


async def flag_internal(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> None:
    async with maker() as session:
        await session.execute(update(Merchant).where(Merchant.id == merchant_id).values(is_internal=True))
        await session.commit()


async def add_settled_sale(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> None:
    now = datetime.now(UTC)
    async with maker() as session:
        session.add(
            PayOrder(
                session_id=uuid.uuid4().hex[:32],
                merchant_id=merchant_id,
                status="settled",
                reconciliation_status="reconciled",
                settlement_asset="KAS",
                settlement_chain="kaspa",
                rail="kaspa",
                settlement_address=MERCHANT_ADDRESS,
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("10.00"),
                gross_sompi=100_000_000,
                kas_usd_rate=Decimal("0.10000000"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=100_000_000,
                net_settlement_usd=Decimal("10.00"),
                receipt_id=uuid.uuid4().hex[:32],
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
                settled_at=now,
                kas_tx_id=uuid.uuid4().hex + uuid.uuid4().hex,
            )
        )
        await session.commit()


async def publish_showcase(
    client: httpx.AsyncClient,
    maker: async_sessionmaker[AsyncSession],
    admin_key: str,
    *,
    name: str,
    category: str,
    channel_type: str,
    link_slug: str,
    address: str,
) -> uuid.UUID:
    merchant_id, key = await make_merchant(maker, address=address)
    async with maker() as session:
        session.add(PayLink(merchant_id=merchant_id, slug=link_slug, title="Coffee", amount_mode="custom"))
        await session.commit()
    res = await client.put(
        "/api/merchant/showcase",
        json={
            **PROFILE,
            "business_name": name,
            "category": category,
            "channel_type": channel_type,
            "pay_link_slug": link_slug,
        },
        headers=bearer(key),
    )
    assert res.status_code == 200, res.text
    listing = await client.get("/api/admin/merchants/showcase?status=pending", headers=bearer(admin_key))
    assert listing.status_code == 200, listing.text
    profile_id = next(item["id"] for item in listing.json()["profiles"] if item["business_name"] == name)
    approved = await client.post(
        f"/api/admin/merchants/showcase/{profile_id}/review",
        json={"decision": "approve"},
        headers=bearer(admin_key),
    )
    assert approved.status_code == 200, approved.text
    return merchant_id


@pytest.mark.asyncio
async def test_internal_merchant_excluded_from_showcase_counts_but_still_listed_and_payable(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: Any,
) -> None:
    admin_id, admin_key = await make_merchant(sessionmaker)
    override_settings(upstream_admin_merchant_ids=json.dumps([str(admin_id)]))

    public_id = await publish_showcase(
        client,
        sessionmaker,
        admin_key,
        name="Public Bakery",
        category="retail",
        channel_type="shopify",
        link_slug="public-bakery",
        address=PAYER_ADDRESS,
    )
    internal_id = await publish_showcase(
        client,
        sessionmaker,
        admin_key,
        name="Internal Test Store",
        category="food-and-drink",
        channel_type="online_store",
        link_slug="internal-store",
        address=OTHER_ADDRESS,
    )
    await add_settled_sale(sessionmaker, public_id)
    await add_settled_sale(sessionmaker, internal_id)

    before = (await client.get("/v1/merchants")).json()
    assert before["total"] == 2
    names_before = {row["business_name"] for row in before["merchants"]}
    assert names_before == {"Public Bakery", "Internal Test Store"}

    await flag_internal(sessionmaker, internal_id)

    after = (await client.get("/v1/merchants")).json()
    names_after = {row["business_name"] for row in after["merchants"]}
    assert names_after == {"Public Bakery", "Internal Test Store"}
    assert after["total"] == 1
    categories = {row["slug"]: row["count"] for row in after["categories"]}
    channels = {row["slug"]: row["count"] for row in after["channel_types"]}
    assert categories["retail"] == 1
    assert categories["food-and-drink"] == 0
    assert channels["shopify"] == 1
    assert channels["online_store"] == 0

    opened = await client.post("/v1/pay/links/public/internal-store/sessions", json={"fiat_amount": "4.50"})
    assert opened.status_code == 201, opened.text
    assert opened.json()["merchant_id"] == str(internal_id)

    async with sessionmaker() as session:
        endpoint = Endpoint(
            merchant_id=internal_id,
            slug="internal-listed-api",
            name="Internal listed API",
            upstream_url="https://api.upstream.test/v1",
            is_public_listed=True,
            is_active=True,
            price_sompi=2_000_000_000,
        )
        session.add(endpoint)
        await session.commit()

    directory = await client.get("/v1/directory")
    assert directory.status_code == 200, directory.text
    slugs = {entry["slug"] for entry in directory.json()["endpoints"]}
    assert "internal-listed-api" in slugs


@pytest.mark.asyncio
async def test_new_merchant_defaults_to_not_internal(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    merchant_id, _key = await make_merchant(sessionmaker)
    async with sessionmaker() as session:
        merchant = await session.get(Merchant, merchant_id)
        assert merchant is not None
        assert merchant.is_internal is False
