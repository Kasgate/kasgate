"""Merchant showcase tests: migration 0036, eligibility, validation, moderation, public listing, and CLI."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.merchant_showcase import slugify, validate_public_https_url
from app.models import Channel, ChannelStatus, Merchant, PayLink
from app.security import generate_api_key, hash_api_key
from tests.conftest import PgServer, alembic_config

GATEWAY_DIR = Path(__file__).resolve().parents[1]
SCRIPT = GATEWAY_DIR.parents[1] / "scripts" / "review_merchant_showcase.py"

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
    maker: async_sessionmaker[AsyncSession], *, verified: bool = True, email: str | None = None
) -> tuple[uuid.UUID, str]:
    key = generate_api_key()
    merchant = Merchant(
        display_name="Shop",
        api_key_hash=hash_api_key(key),
        email=email or f"{uuid.uuid4().hex}@example.com",
        email_verified_at=datetime.now(UTC) if verified else None,
    )
    async with maker() as session:
        session.add(merchant)
        await session.commit()
        return merchant.id, key


async def add_pay_link(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, slug: str, **kw: Any) -> None:
    async with maker() as session:
        session.add(
            PayLink(
                merchant_id=merchant_id,
                slug=slug,
                title="Coffee",
                amount_mode="custom",
                **kw,
            )
        )
        await session.commit()


async def add_channel(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, status: ChannelStatus) -> None:
    async with maker() as session:
        session.add(
            Channel(
                covenant_id=uuid.uuid4().hex + uuid.uuid4().hex,
                slug="chan",
                merchant_id=merchant_id,
                buyer_pubkey="b" * 64,
                capacity_sompi=1000,
                funding_tx_id=uuid.uuid4().hex + uuid.uuid4().hex,
                output_index=0,
                open_daa=1,
                timeout_daa=100,
                status=status,
                script_public_key="00",
                merchant_pubkey="c" * 64,
                price_sompi=10,
            )
        )
        await session.commit()


async def eligible_merchant(
    maker: async_sessionmaker[AsyncSession], link_slug: str | None = None
) -> tuple[uuid.UUID, str]:
    mid, key = await make_merchant(maker)
    await add_pay_link(maker, mid, link_slug or f"link-{uuid.uuid4().hex[:10]}")
    return mid, key


async def put(client: httpx.AsyncClient, key: str, **overrides: Any) -> httpx.Response:
    body = {**PROFILE, **overrides}
    return await client.put("/api/merchant/showcase", json=body, headers=bearer(key))


async def approve_all(client: httpx.AsyncClient, admin_key: str) -> None:
    listing = await client.get("/api/admin/merchants/showcase?status=pending", headers=bearer(admin_key))
    assert listing.status_code == 200, listing.text
    for item in listing.json()["profiles"]:
        res = await client.post(
            f"/api/admin/merchants/showcase/{item['id']}/review",
            json={"decision": "approve"},
            headers=bearer(admin_key),
        )
        assert res.status_code == 200, res.text


@pytest.fixture
def admin(override_settings: Any) -> Iterator[None]:
    yield


async def setup_admin(maker: async_sessionmaker[AsyncSession], override_settings: Any) -> str:
    mid, key = await make_merchant(maker)
    override_settings(upstream_admin_merchant_ids=json.dumps([str(mid)]))
    return key


# ---------------------------------------------------------------- migration


async def test_migration_0036_upgrade_and_downgrade_postgres(pg_server: PgServer) -> None:
    db_name = "kasgate_mig_0036_test"
    db_url = pg_server.make_url(db_name)
    pg_server.create_database(db_name)
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.upgrade, cfg, "0035_directory_category_cleanup")
    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert "merchant_showcase_profiles" not in tables
        await asyncio.to_thread(command.upgrade, cfg, "0036_merchant_showcase")
        async with engine.connect() as conn:
            cols = await conn.run_sync(
                lambda c: {col["name"]: col for col in inspect(c).get_columns("merchant_showcase_profiles")}
            )
            idx = await conn.run_sync(lambda c: inspect(c).get_indexes("merchant_showcase_profiles"))
        assert set(cols) >= {
            "id",
            "merchant_id",
            "opted_in",
            "status",
            "business_name",
            "slug",
            "channel_type",
            "website_url",
            "category",
            "short_description",
            "city",
            "country",
            "logo_url",
            "pay_link_slug",
            "submitted_at",
            "reviewed_at",
            "reviewed_by_merchant_id",
            "rejection_reason",
            "created_at",
            "updated_at",
        }
        public = [i for i in idx if i["name"] == "ix_merchant_showcase_profiles_public"]
        assert public and public[0]["column_names"] == ["opted_in", "status", "category", "channel_type"]
        async with engine.begin() as conn:
            mid = (
                await conn.execute(
                    text(
                        "INSERT INTO merchants (id, display_name, api_key_hash) "
                        "VALUES (gen_random_uuid(), 'm', repeat('a', 64)) RETURNING id"
                    )
                )
            ).scalar_one()
            await conn.execute(
                text(
                    "INSERT INTO merchant_showcase_profiles "
                    "(id, merchant_id, business_name, slug, channel_type, website_url, category, short_description) "
                    "VALUES (gen_random_uuid(), :m, 'Shop', 'shop-one', 'website', 'https://shop.example.com', "
                    "'retail', 'A nice little shop.')"
                ),
                {"m": mid},
            )
            row = (await conn.execute(text("SELECT opted_in, status FROM merchant_showcase_profiles"))).one()
            assert row.opted_in is False and row.status == "draft"
        await asyncio.to_thread(command.downgrade, cfg, "0035_directory_category_cleanup")
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert "merchant_showcase_profiles" not in tables
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await engine.dispose()


def test_migration_0036_sqlite_step_directly(tmp_path: Path) -> None:
    """Run only 0036 on SQLite against a minimal merchants table."""
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    spec = importlib.util.spec_from_file_location(
        "mig0036", GATEWAY_DIR / "alembic" / "versions" / "0036_merchant_showcase.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    engine = create_engine(f"sqlite:///{tmp_path / 'step.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE merchants (id CHAR(32) PRIMARY KEY)")
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
        names = inspect(conn).get_table_names()
        assert "merchant_showcase_profiles" in names
        with Operations.context(ctx):
            mod.downgrade()
        assert "merchant_showcase_profiles" not in inspect(conn).get_table_names()


# ---------------------------------------------------------------- validation units


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "javascript:alert(1)",
        "data:text/html,hi",
        "https://user:pass@example.com",
        "https://user@example.com",
        "https://localhost/",
        "https://localhost.localdomain/",
        "https://foo.local/",
        "https://127.0.0.1/",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/",
        "https://192.168.1.1/",
        "https://172.16.0.1/",
        "https://100.64.0.1/",
        "https://0.0.0.0/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[fc00::1]/",
        "https://[fe80::1]/",
        "https://2130706433/",
        "https://0x7f000001/",
        "https://intranet/",
        "https://example.com/#frag",
        "https://example.com/a b",
        "ftp://example.com",
    ],
)
def test_url_validator_rejects_unsafe(url: str) -> None:
    with pytest.raises(ValueError):
        validate_public_https_url(url, "website_url")


@pytest.mark.parametrize("url", ["https://example.com", "https://shop.example.co.uk/path?a=1", "https://8.8.8.8/"])
def test_url_validator_accepts_public(url: str) -> None:
    assert validate_public_https_url(url, "website_url") == url


def test_slugify_handles_short_and_non_ascii() -> None:
    assert slugify("Blue Lagoon Coffee") == "blue-lagoon-coffee"
    assert slugify("Caf\u00e9 M\u00fcnchen") == "cafe-munchen"
    assert slugify("\u65e5\u672c") == "merchant"
    assert len(slugify("A")) >= 3
    assert len(slugify("x" * 300)) <= 80
    assert slugify("  --Hello,  World!!  ") == "hello-world"


# ---------------------------------------------------------------- merchant self service


async def test_default_profile_null_and_eligibility(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _mid, key = await make_merchant(sessionmaker, verified=False)
    res = await client.get("/api/merchant/showcase", headers=bearer(key))
    assert res.status_code == 200
    data = res.json()
    assert data["profile"] is None
    assert data["eligibility"] == {
        "email_verified": False,
        "has_active_pay_link": False,
        "has_connected_store": False,
        "eligible": False,
        "reasons": data["eligibility"]["reasons"],
    }
    assert len(data["eligibility"]["reasons"]) == 2
    assert (await client.get("/api/merchant/showcase")).status_code == 401


async def test_eligibility_enforced_on_opt_in(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, key = await make_merchant(sessionmaker, verified=False)
    await add_pay_link(sessionmaker, mid, "unverified-link")
    res = await put(client, key)
    assert res.status_code == 422 and "email" in res.json()["detail"].lower()

    mid2, key2 = await make_merchant(sessionmaker, verified=True)
    res = await put(client, key2)
    assert res.status_code == 422 and "payment link" in res.json()["detail"]
    await add_pay_link(sessionmaker, mid2, "inactive-link", is_active=False)
    assert (await put(client, key2)).status_code == 422

    # Saving a draft while opted out is allowed without eligibility.
    res = await put(client, key2, opted_in=False)
    assert res.status_code == 200, res.text
    assert res.json()["profile"]["opted_in"] is False
    assert res.json()["profile"]["status"] == "draft"


async def test_open_channel_counts_as_connected_store(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, key = await make_merchant(sessionmaker)
    await add_channel(sessionmaker, mid, ChannelStatus.CLOSED)
    assert (await put(client, key)).status_code == 422
    mid2, key2 = await make_merchant(sessionmaker)
    await add_channel(sessionmaker, mid2, ChannelStatus.OPEN)
    res = await put(client, key2)
    assert res.status_code == 200, res.text
    assert res.json()["eligibility"]["has_connected_store"] is True
    assert res.json()["profile"]["status"] == "pending"


async def test_expired_pay_link_not_active(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, key = await make_merchant(sessionmaker)
    await add_pay_link(sessionmaker, mid, "expired-link", expires_at=datetime.now(UTC) - timedelta(days=1))
    assert (await put(client, key)).status_code == 422


async def test_slug_auto_collision_and_validation(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _a, ka = await eligible_merchant(sessionmaker)
    _b, kb = await eligible_merchant(sessionmaker)
    _c, kc = await eligible_merchant(sessionmaker)
    ra = await put(client, ka, opted_in=False)
    rb = await put(client, kb, opted_in=False)
    assert ra.json()["profile"]["slug"] == "blue-lagoon-coffee"
    assert rb.json()["profile"]["slug"] == "blue-lagoon-coffee-2"
    # Updating without a slug keeps the existing slug.
    again = await put(client, kb, opted_in=False, city="Hanoi")
    assert again.json()["profile"]["slug"] == "blue-lagoon-coffee-2"
    taken = await put(client, kc, opted_in=False, slug="blue-lagoon-coffee")
    assert taken.status_code == 409
    for bad in ["AB", "Bad Slug", "-abc", "abc-", "a", "x" * 81, "under_score", "caf\u00e9-shop"]:
        res = await put(client, kc, opted_in=False, slug=bad)
        assert res.status_code == 422, (bad, res.text)
    ok = await put(client, kc, opted_in=False, slug="my-custom-shop")
    assert ok.status_code == 200 and ok.json()["profile"]["slug"] == "my-custom-shop"
    short = await put(client, kc, opted_in=False, business_name="\u65e5\u672c", slug=None)
    assert short.status_code == 200


@pytest.mark.parametrize("field", ["website_url", "logo_url"])
@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "javascript:alert(1)",
        "data:text/html,x",
        "https://u:p@example.com",
        "https://localhost",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://10.0.0.1",
        "https://[::1]",
        "https://[::ffff:127.0.0.1]",
    ],
)
async def test_put_rejects_unsafe_urls(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], field: str, url: str
) -> None:
    _m, key = await eligible_merchant(sessionmaker)
    res = await put(client, key, **{field: url})
    assert res.status_code == 422, res.text


async def test_description_normalization_and_tamper_rejection(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _m, key = await eligible_merchant(sessionmaker)
    res = await put(client, key, short_description="  Great   coffee\n and  tea shop. ")
    assert res.status_code == 200, res.text
    assert res.json()["profile"]["short_description"] == "Great coffee and tea shop."
    assert (await put(client, key, short_description="short")).status_code == 422
    assert (await put(client, key, short_description="<b>markup here</b>")).status_code == 422
    for field, value in [
        ("status", "approved"),
        ("reviewed_at", "2026-01-01T00:00:00Z"),
        ("rejection_reason", "x"),
        ("reviewed_by_merchant_id", str(uuid.uuid4())),
    ]:
        res = await put(client, key, **{field: value})
        assert res.status_code == 422, (field, res.text)
    assert (await put(client, key, channel_type="marketplace")).status_code == 422
    assert (await put(client, key, category="weapons")).status_code == 422


async def test_pay_link_slug_ownership_and_active(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, key = await eligible_merchant(sessionmaker, "mine-link")
    other, _ = await eligible_merchant(sessionmaker, "other-link")
    await add_pay_link(sessionmaker, mid, "mine-off", is_active=False)
    assert (await put(client, key, pay_link_slug="other-link")).status_code == 422
    assert (await put(client, key, pay_link_slug="mine-off")).status_code == 422
    assert (await put(client, key, pay_link_slug="does-not-exist")).status_code == 422
    res = await put(client, key, pay_link_slug="mine-link")
    assert res.status_code == 200, res.text
    assert res.json()["profile"]["pay_link_slug"] == "mine-link"
    assert other != mid


async def test_rate_limit_put(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: Any
) -> None:
    _m, key = await eligible_merchant(sessionmaker)
    override_settings(rl_merchant_showcase_update_per_merchant_per_hour=2)
    assert (await put(client, key, opted_in=False)).status_code == 200
    assert (await put(client, key, opted_in=False)).status_code == 200
    res = await put(client, key, opted_in=False)
    assert res.status_code == 429


# ---------------------------------------------------------------- moderation and public listing


async def test_moderation_flow_and_public_visibility(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: Any
) -> None:
    admin_key = await setup_admin(sessionmaker, override_settings)
    _m, key = await eligible_merchant(sessionmaker, "visible-link")
    res = await put(client, key, pay_link_slug="visible-link", city="Hanoi", country="Vietnam")
    assert res.status_code == 200, res.text
    profile = res.json()["profile"]
    assert profile["status"] == "pending" and profile["submitted_at"]

    public = (await client.get("/v1/merchants")).json()
    assert public["merchants"] == [] and public["total"] == 0

    _o, other_key = await eligible_merchant(sessionmaker)
    assert (await client.get("/api/admin/merchants/showcase", headers=bearer(other_key))).status_code == 403
    assert (
        await client.post(
            f"/api/admin/merchants/showcase/{profile['id']}/review",
            json={"decision": "approve"},
            headers=bearer(other_key),
        )
    ).status_code == 403
    assert (await client.get("/api/admin/merchants/showcase")).status_code == 401

    listing = await client.get("/api/admin/merchants/showcase", headers=bearer(admin_key))
    assert listing.status_code == 200
    items = listing.json()["profiles"]
    assert len(items) == 1 and items[0]["slug"] == "blue-lagoon-coffee"
    assert items[0]["merchant_email"] and items[0]["eligible"] is True
    assert items[0]["has_active_pay_link"] is True and items[0]["email_verified"] is True

    # Reject requires a reason.
    pid = profile["id"]
    for body in [{"decision": "reject"}, {"decision": "reject", "reason": "   "}]:
        assert (
            await client.post(f"/api/admin/merchants/showcase/{pid}/review", json=body, headers=bearer(admin_key))
        ).status_code == 422
    rej = await client.post(
        f"/api/admin/merchants/showcase/{pid}/review",
        json={"decision": "reject", "reason": "Website is unreachable"},
        headers=bearer(admin_key),
    )
    assert rej.status_code == 200 and rej.json()["profile"]["status"] == "rejected"
    mine = (await client.get("/api/merchant/showcase", headers=bearer(key))).json()["profile"]
    assert mine["rejection_reason"] == "Website is unreachable"
    rejected = await client.get("/api/admin/merchants/showcase?status=rejected", headers=bearer(admin_key))
    assert rejected.json()["total"] == 1
    assert (
        await client.get("/api/admin/merchants/showcase?status=bogus", headers=bearer(admin_key))
    ).status_code == 422

    # Resubmit, then approve.
    res = await put(client, key, pay_link_slug="visible-link", city="Hanoi", country="Vietnam")
    assert res.json()["profile"]["status"] == "pending"
    assert res.json()["profile"]["rejection_reason"] is None
    ok = await client.post(
        f"/api/admin/merchants/showcase/{pid}/review", json={"decision": "approve"}, headers=bearer(admin_key)
    )
    assert ok.status_code == 200
    approved = ok.json()["profile"]
    assert approved["status"] == "approved" and approved["reviewed_at"] and approved["rejection_reason"] is None
    assert approved["reviewed_by_merchant_id"]
    missing = await client.post(
        f"/api/admin/merchants/showcase/{uuid.uuid4()}/review",
        json={"decision": "approve"},
        headers=bearer(admin_key),
    )
    assert missing.status_code == 404

    public = (await client.get("/v1/merchants")).json()
    assert public["total"] == 1
    item = public["merchants"][0]
    assert set(item) == {
        "id",
        "slug",
        "business_name",
        "channel_type",
        "website_url",
        "category",
        "short_description",
        "city",
        "country",
        "logo_url",
        "pay_link_slug",
        "approved_at",
    }
    assert item["approved_at"] and item["pay_link_slug"] == "visible-link"
    assert item["id"] == pid
    counts = {c["slug"]: c for c in public["categories"]}
    assert counts["food-and-drink"] == {"slug": "food-and-drink", "label": "Food and Drink", "count": 1}
    assert counts["retail"]["count"] == 0
    chans = {c["slug"]: c for c in public["channel_types"]}
    assert chans["online_store"]["count"] == 1 and chans["online_store"]["label"] == "Online Store"
    blob = json.dumps(public)
    assert str(_m) not in blob and "merchant_id" not in blob and "@example.com" not in blob

    # Unchanged resubmission keeps approval.
    same = await put(client, key, pay_link_slug="visible-link", city="Hanoi", country="Vietnam")
    assert same.json()["profile"]["status"] == "approved"

    # Editing a public field on an approved profile returns it to pending and hides it.
    edited = await put(
        client,
        key,
        pay_link_slug="visible-link",
        city="Hanoi",
        country="Vietnam",
        website_url="https://evil.example.org",
    )
    assert edited.json()["profile"]["status"] == "pending"
    assert (await client.get("/v1/merchants")).json()["total"] == 0
    await approve_all(client, admin_key)
    assert (await client.get("/v1/merchants")).json()["total"] == 1

    # Opting out hides immediately; opting back in requires re-approval.
    off = await put(
        client,
        key,
        opted_in=False,
        pay_link_slug="visible-link",
        city="Hanoi",
        country="Vietnam",
        website_url="https://evil.example.org",
    )
    assert off.json()["profile"]["opted_in"] is False
    assert (await client.get("/v1/merchants")).json()["total"] == 0
    on = await put(
        client,
        key,
        pay_link_slug="visible-link",
        city="Hanoi",
        country="Vietnam",
        website_url="https://evil.example.org",
    )
    assert on.json()["profile"]["status"] == "pending"
    assert (await client.get("/v1/merchants")).json()["total"] == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("business_name", "New Name"),
        ("slug", "new-slug"),
        ("logo_url", "https://cdn.example.com/logo.png"),
        ("short_description", "Changed description text here."),
        ("channel_type", "shopify"),
        ("category", "retail"),
        ("city", "Da Nang"),
        ("country", "Vietnam"),
        ("pay_link_slug", "second-link"),
    ],
)
async def test_each_public_field_edit_resets_approval(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: Any,
    field: str,
    value: str,
) -> None:
    admin_key = await setup_admin(sessionmaker, override_settings)
    mid, key = await eligible_merchant(sessionmaker, f"first-{uuid.uuid4().hex[:8]}")
    await add_pay_link(sessionmaker, mid, "second-link")
    assert (await put(client, key)).status_code == 200
    await approve_all(client, admin_key)
    assert (await client.get("/v1/merchants")).json()["total"] == 1
    res = await put(client, key, **{field: value})
    assert res.status_code == 200, res.text
    assert res.json()["profile"]["status"] == "pending"
    assert (await client.get("/v1/merchants")).json()["total"] == 0


async def test_unverified_or_disabled_owner_hidden(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: Any
) -> None:
    admin_key = await setup_admin(sessionmaker, override_settings)
    mid, key = await eligible_merchant(sessionmaker)
    assert (await put(client, key)).status_code == 200
    await approve_all(client, admin_key)
    assert (await client.get("/v1/merchants")).json()["total"] == 1
    async with sessionmaker() as session:
        await session.execute(text("UPDATE merchants SET email_verified_at = NULL WHERE id = :m"), {"m": mid})
        await session.commit()
    assert (await client.get("/v1/merchants")).json()["total"] == 0


async def test_admin_approve_requires_eligibility(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: Any
) -> None:
    admin_key = await setup_admin(sessionmaker, override_settings)
    mid, key = await eligible_merchant(sessionmaker)
    profile = (await put(client, key)).json()["profile"]
    async with sessionmaker() as session:
        await session.execute(text("UPDATE pay_links SET is_active = false WHERE merchant_id = :m"), {"m": mid})
        await session.commit()
    res = await client.post(
        f"/api/admin/merchants/showcase/{profile['id']}/review",
        json={"decision": "approve"},
        headers=bearer(admin_key),
    )
    assert res.status_code == 422


async def test_public_filters_search_and_pagination(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: Any
) -> None:
    admin_key = await setup_admin(sessionmaker, override_settings)
    specs = [
        ("Alpha Store", "retail", "shopify", "Hanoi", "Vietnam", "Quality goods for everyone."),
        ("Beta Bakery", "food-and-drink", "brick_and_mortar", "Hue", "Vietnam", "Fresh bread baked 100% daily."),
        ("Gamma Games", "gaming", "website", "Berlin", "Germany", "Indie games and merch_store."),
        ("Delta Draft", "services", "website", "Paris", "France", "Hidden draft listing here."),
    ]
    keys = []
    for i, (name, cat, chan, city, country, desc) in enumerate(specs):
        _m, key = await eligible_merchant(sessionmaker)
        keys.append(key)
        res = await put(
            client,
            key,
            business_name=name,
            category=cat,
            channel_type=chan,
            city=city,
            country=country,
            short_description=desc,
            opted_in=i != 3,
        )
        assert res.status_code == 200, res.text
    await approve_all(client, admin_key)

    async def get(qs: str = "") -> dict[str, Any]:
        res = await client.get(f"/v1/merchants{qs}")
        assert res.status_code == 200, res.text
        data: dict[str, Any] = res.json()
        return data

    everything = await get()
    assert everything["total"] == 3
    names = {m["business_name"] for m in everything["merchants"]}
    assert "Delta Draft" not in names
    assert (await get("?category=retail"))["total"] == 1
    assert (await get("?channel_type=website"))["total"] == 1
    assert (await get("?q=vietnam"))["total"] == 2
    assert (await get("?q=ALPHA"))["total"] == 1
    assert (await get("?q=100%25"))["total"] == 1
    assert (await get("?q=merch_store"))["total"] == 1
    assert (await get("?q=merchXstore"))["total"] == 0
    assert (await get("?q=%25"))["total"] == 1
    assert (await get("?q=_"))["total"] == 1
    page1 = await get("?limit=2&offset=0")
    page2 = await get("?limit=2&offset=2")
    assert len(page1["merchants"]) == 2 and len(page2["merchants"]) == 1
    assert page1["total"] == page2["total"] == 3
    ids = {m["id"] for m in page1["merchants"]} | {m["id"] for m in page2["merchants"]}
    assert len(ids) == 3
    for bad in ["?limit=0", "?limit=101", "?offset=-1", "?category=nope", "?channel_type=nope"]:
        assert (await client.get(f"/v1/merchants{bad}")).status_code == 422
    cats = {c["slug"]: c["count"] for c in everything["categories"]}
    assert cats["retail"] == 1 and cats["services"] == 0 and cats["gaming"] == 1


# ---------------------------------------------------------------- CLI


def load_cli() -> Any:
    spec = importlib.util.spec_from_file_location("review_merchant_showcase", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeApi:
    def __init__(self) -> None:
        self.profiles = [
            {"id": "p1", "slug": "alpha", "status": "pending", "rejection_reason": None},
            {"id": "p2", "slug": "beta", "status": "approved", "rejection_reason": None},
        ]
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, base_url: str, api_key: str, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET":
            status_filter = path.split("status=")[1].split("&")[0]
            rows = [p for p in self.profiles if status_filter in ("all", p["status"])]
            return {"profiles": rows, "total": len(rows)}
        pid = path.split("/")[-2]
        target = next(p for p in self.profiles if p["id"] == pid)
        assert body is not None
        if body["decision"] == "approve":
            target["status"] = "approved"
            target["rejection_reason"] = None
        else:
            target["status"] = "rejected"
            target["rejection_reason"] = body["reason"]
        return {"profile": dict(target)}


def test_cli_list_approve_reject(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cli = load_cli()
    fake = FakeApi()
    monkeypatch.setattr(cli, "_request", fake)
    monkeypatch.setenv("KASGATE_ADMIN_API_KEY", "kg_test_admin_key")
    assert cli.main(["--list"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "pending" and [p["slug"] for p in out["profiles"]] == ["alpha"]
    assert cli.main(["--list", "--status", "all"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 2

    assert cli.main(["--approve", "alpha"]) == 0
    assert fake.profiles[0]["status"] == "approved"
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert len(posts) == 1
    # Idempotent: approving again sends no review.
    capsys.readouterr()
    assert cli.main(["--approve", "alpha"]) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] is True
    assert len([c for c in fake.calls if c[0] == "POST"]) == 1

    assert cli.main(["--reject", "beta"]) == 1
    assert "--reason" in capsys.readouterr().err
    assert cli.main(["--reject", "beta", "--reason", "Broken site"]) == 0
    assert fake.profiles[1]["status"] == "rejected" and fake.profiles[1]["rejection_reason"] == "Broken site"
    capsys.readouterr()
    assert cli.main(["--reject", "beta", "--reason", "Broken site"]) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] is True
    assert cli.main(["--approve", "missing"]) == 1
    assert "no showcase profile" in capsys.readouterr().err


def test_cli_requires_key(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cli = load_cli()
    monkeypatch.delenv("KASGATE_ADMIN_API_KEY", raising=False)
    assert cli.main(["--list"]) == 1
    assert "admin API key missing" in capsys.readouterr().err
    with pytest.raises(cli.CliError):
        cli._request("http://example.com", "k", "GET", "/x")
