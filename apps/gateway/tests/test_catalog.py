"""Public agent catalog: /v1/catalog, /.well-known/x402, /llms.txt, caching, pagination, no secret leakage."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Merchant
from app.schemas import CatalogEndpoint, CatalogPage
from tests.conftest import PRICE_SOMPI, UPSTREAM_SECRET, Seed
from tests.test_api import bearer, endpoint_payload

SECRET_MARKERS = (
    UPSTREAM_SECRET,
    "very-secret",
    "feeds.example.com",
    "api.upstream.test",
    "merchant-private@example.com",
    "api_key",
    "kg_",
)


def _assert_public_item(item: CatalogEndpoint | dict[str, Any], slug: str) -> CatalogEndpoint:
    parsed = item if isinstance(item, CatalogEndpoint) else CatalogEndpoint.model_validate(item)
    assert parsed.slug == slug
    assert parsed.price_currency == "KAS"
    assert parsed.price_sompi == PRICE_SOMPI
    assert parsed.price_kas is not None
    assert parsed.price_usd_micros is None
    assert parsed.price_usd is None
    assert parsed.network == "kaspa:testnet-10"
    assert parsed.schemes == ["kaspa-exact-v1", "kasgate-prepaid-v1"]  # CONTRACT v2.11: prepaid debits too
    assert parsed.prepaid_only is False
    assert parsed.paid_url == f"http://gateway.test/p/{slug}"
    assert isinstance(parsed.input_schema, dict) and parsed.input_schema.get("type") == "object"
    assert parsed.methods
    return parsed


def _assert_no_secrets(text: str) -> None:
    lowered = text.lower()
    for marker in SECRET_MARKERS:
        assert marker.lower() not in lowered


async def _mark_merchant_email(sessionmaker: async_sessionmaker[AsyncSession], seed: Seed) -> None:
    async with sessionmaker() as session:
        await session.execute(
            update(Merchant).where(Merchant.id == seed.merchant_id).values(email="merchant-private@example.com")
        )
        await session.commit()


async def test_catalog_and_well_known_list_only_public_listed_endpoints(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await _mark_merchant_email(sessionmaker, seeded)
    hidden = await client.post(
        "/v1/endpoints", json=endpoint_payload(slug="hidden-catalog", is_public_listed=False), headers=bearer(seeded)
    )
    assert hidden.status_code == 201
    listed = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug="catalog-extra",
            description="listed extra",
            is_public_listed=True,
        ),
        headers=bearer(seeded),
    )
    assert listed.status_code == 201

    for path in ("/v1/catalog", "/.well-known/x402"):
        response = await client.get(path)
        assert response.status_code == 200
        assert "max-age=30" in response.headers["cache-control"]
        assert response.headers["etag"].startswith('"') and response.headers["etag"].endswith('"')
        page = CatalogPage.model_validate(response.json())
        slugs = [item.slug for item in page.items]
        assert "weather" in slugs
        assert "catalog-extra" in slugs
        assert "hidden-catalog" not in slugs
        assert page.next_cursor is None
        assert page.limit == 50
        assert page.x402_version == 2 and page.scheme == "kaspa-exact-v1"
        assert page.network == "kaspa:testnet-10"
        assert page.gateway_base_url == "http://gateway.test"
        for item in page.items:
            _assert_public_item(item, item.slug)
        _assert_no_secrets(response.text)
        # The two catalog URLs must agree on the public contract (etag is of the exact body).
        other = "/.well-known/x402" if path == "/v1/catalog" else "/v1/catalog"
        twin = await client.get(other)
        assert twin.json() == response.json()
        assert twin.headers["etag"] == response.headers["etag"]


async def test_catalog_if_none_match_returns_304(client: httpx.AsyncClient, seeded: Seed, redis: Any) -> None:
    first = await client.get("/v1/catalog")
    assert first.status_code == 200
    etag = first.headers["etag"]
    cached = await client.get("/v1/catalog", headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""
    assert cached.headers["etag"] == etag
    weak = await client.get("/v1/catalog", headers={"If-None-Match": f"W/{etag}"})
    assert weak.status_code == 304
    # A different page has a different body and must not 304 under the first page's etag.
    page2 = await client.get("/v1/catalog", params={"limit": 1}, headers={"If-None-Match": etag})
    assert page2.status_code == 200
    assert page2.headers["etag"] != etag


async def test_catalog_is_cached_for_30s_and_omits_unlisted_until_expiry(
    client: httpx.AsyncClient, seeded: Seed, redis: Any
) -> None:
    first = await client.get("/v1/catalog")
    assert first.status_code == 200
    assert 0 < await redis.ttl("kasgate:catalog:v4") <= 30
    created = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug="catalog-cached-later",
            is_public_listed=True,
        ),
        headers=bearer(seeded),
    )
    assert created.status_code == 201
    second = await client.get("/v1/catalog")
    assert second.json() == first.json()
    await redis.delete("kasgate:catalog:v4")
    third = await client.get("/v1/catalog")
    assert {item["slug"] for item in third.json()["items"]} >= {"weather", "catalog-cached-later"}


async def test_catalog_pagination_and_query(client: httpx.AsyncClient, seeded: Seed, redis: Any) -> None:
    for slug, name, description in (
        ("catalog-alpha", "Alpha Weather", "forecasts"),
        ("catalog-beta", "Beta Prices", "market data"),
        ("catalog-gamma", "Gamma News", "headlines"),
    ):
        response = await client.post(
            "/v1/endpoints",
            json=endpoint_payload(slug=slug, name=name, description=description, is_public_listed=True),
            headers=bearer(seeded),
        )
        assert response.status_code == 201
    await redis.delete("kasgate:catalog:v4")

    first = await client.get("/v1/catalog", params={"limit": 2})
    page = CatalogPage.model_validate(first.json())
    assert len(page.items) == 2
    assert page.limit == 2
    assert page.next_cursor
    seen = [item.slug for item in page.items]

    second = await client.get("/v1/catalog", params={"limit": 2, "cursor": page.next_cursor})
    nxt = CatalogPage.model_validate(second.json())
    seen.extend(item.slug for item in nxt.items)
    assert len(set(seen)) == len(seen)
    assert {"weather", "catalog-alpha", "catalog-beta", "catalog-gamma"} <= set(seen)

    # Walking off the end yields an empty page, not an error.
    if nxt.next_cursor:
        last = await client.get("/v1/catalog", params={"limit": 2, "cursor": nxt.next_cursor})
        assert last.status_code == 200
        # May still have leftover items if more than 4 exist; either way the cursor must be well-formed.

    searched = await client.get("/v1/catalog", params={"q": "market"})
    hits = CatalogPage.model_validate(searched.json())
    assert [item.slug for item in hits.items] == ["catalog-beta"]

    named = await client.get("/v1/catalog", params={"q": "Weather"})
    assert {"weather", "catalog-alpha"} <= {item.slug for item in CatalogPage.model_validate(named.json()).items}


async def test_catalog_rejects_an_invalid_cursor_and_out_of_range_limit(
    client: httpx.AsyncClient, seeded: Seed
) -> None:
    assert (await client.get("/v1/catalog", params={"cursor": "not-a-cursor"})).status_code == 422
    assert (await client.get("/v1/catalog", params={"limit": 0})).status_code == 422
    assert (await client.get("/v1/catalog", params={"limit": 201})).status_code == 422


async def test_catalog_item_returns_a_listed_endpoint_and_404s_otherwise(
    client: httpx.AsyncClient, seeded: Seed
) -> None:
    hidden = await client.post(
        "/v1/endpoints", json=endpoint_payload(slug="secret-item", is_public_listed=False), headers=bearer(seeded)
    )
    assert hidden.status_code == 201
    found = await client.get("/v1/catalog/weather")
    assert found.status_code == 200
    _assert_public_item(found.json(), "weather")
    _assert_no_secrets(found.text)
    assert "etag" in found.headers
    not_modified = await client.get("/v1/catalog/weather", headers={"If-None-Match": found.headers["etag"]})
    assert not_modified.status_code == 304
    missing = await client.get("/v1/catalog/secret-item")
    assert missing.status_code == 404
    assert missing.json()["error"] == "endpoint_not_found"
    assert (await client.get("/v1/catalog/does-not-exist")).status_code == 404


async def test_llms_txt_describes_agent_payment_and_leaks_no_secrets(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _mark_merchant_email(sessionmaker, seeded)
    response = await client.get("/llms.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    for needle in (
        "PAYMENT-REQUIRED",
        "PAYMENT-SIGNATURE",
        "PAYMENT-RESPONSE",
        "X-KasGate-Response-Hash",
        "0.6 KAS",
        "0.2 KAS",
        "99.0%",
        "1.0%",
        "kaspa:testnet-10",
        "/v1/catalog",
        "/.well-known/x402",
        "KasGateClient.discover",
        "call_with_budget",
        "kasgate-mcp",
        "kasgate-prepaid-v1",
        "/v1/prepaid/challenge",
        "X-KasGate-Prepaid",
        "call_prepaid_endpoint",
        "kasgate-trial-v1",
        "/v1/trials/challenge",
        "X-KasGate-Trial",
        "trial_exhausted",
        "verify_webhook_signature",
    ):
        assert needle in body
    _assert_no_secrets(body)
    assert "TODO" not in body and "FIXME" not in body and "implement later" not in body


async def test_agent_roles_tag_filter_and_validate(client: httpx.AsyncClient, seeded: Seed) -> None:
    tagged = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug="role-coding",
            agent_roles=["coding", "data"],
            category="dev-tools",
            is_public_listed=True,
        ),
        headers=bearer(seeded),
    )
    assert tagged.status_code == 201
    assert tagged.json()["agent_roles"] == ["coding", "data"]
    cheap = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug="role-finance",
            agent_roles=["finance"],
            price_sompi=PRICE_SOMPI // 10,
            is_public_listed=True,
        ),
        headers=bearer(seeded),
    )
    assert cheap.status_code == 201

    for path in ("/v1/catalog", "/.well-known/x402"):
        by_role = CatalogPage.model_validate((await client.get(path, params={"role": "data"})).json())
        assert [item.slug for item in by_role.items] == ["role-coding"]
        assert by_role.items[0].agent_roles == ["coding", "data"]
        assert by_role.items[0].category == "dev-tools"
        by_price = CatalogPage.model_validate((await client.get(path, params={"max_kas": "2"})).json())
        assert [item.slug for item in by_price.items] == ["role-finance"]
        both = CatalogPage.model_validate((await client.get(path, params={"role": "finance", "max_kas": "2"})).json())
        assert [item.slug for item in both.items] == ["role-finance"]
        none = CatalogPage.model_validate((await client.get(path, params={"role": "media"})).json())
        assert none.items == []
        assert (await client.get(path, params={"role": "wizard"})).status_code == 422
        assert (await client.get(path, params={"max_kas": "0"})).status_code == 422

    directory = (await client.get("/v1/directory", params={"role": "coding"})).json()
    assert [entry["slug"] for entry in directory["endpoints"]] == ["role-coding"]
    assert directory["endpoints"][0]["agent_roles"] == ["coding", "data"]
    cheap_directory = (await client.get("/v1/directory", params={"max_kas": "2"})).json()
    assert [entry["slug"] for entry in cheap_directory["endpoints"]] == ["role-finance"]

    patched = await client.patch(
        f"/v1/endpoints/{tagged.json()['id']}", json={"agent_roles": ["research"]}, headers=bearer(seeded)
    )
    assert patched.status_code == 200
    assert patched.json()["agent_roles"] == ["research"]
    nulled = await client.patch(
        f"/v1/endpoints/{tagged.json()['id']}", json={"agent_roles": None}, headers=bearer(seeded)
    )
    assert nulled.status_code == 422


async def test_agent_roles_reject_unknown_and_duplicate_values(client: httpx.AsyncClient, seeded: Seed) -> None:
    for roles in (["wizard"], ["data", "data"], ["Data"], "data"):
        response = await client.post("/v1/endpoints", json=endpoint_payload(agent_roles=roles), headers=bearer(seeded))
        assert response.status_code == 422


async def test_new_endpoint_defaults_to_unlisted_and_still_serves_proxy(
    client: httpx.AsyncClient, seeded: Seed, redis: object
) -> None:
    created = await client.post("/v1/endpoints", json=endpoint_payload(slug="default-unlisted"), headers=bearer(seeded))
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["is_public_listed"] is False

    await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")  # type: ignore[attr-defined]
    catalog_slugs = {item["slug"] for item in (await client.get("/v1/catalog")).json()["items"]}
    assert "default-unlisted" not in catalog_slugs
    assert (await client.get("/v1/catalog/default-unlisted")).status_code == 404

    # Unlisted endpoints still serve 402 challenges identically on /p/<slug>.
    proxy = await client.get("/p/default-unlisted")
    assert proxy.status_code == 402

    # Merchant can still opt in to public listing via PATCH.
    opted_in = await client.patch(
        f"/v1/endpoints/{body['id']}", json={"is_public_listed": True}, headers=bearer(seeded)
    )
    assert opted_in.status_code == 200
    assert opted_in.json()["is_public_listed"] is True
    await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")  # type: ignore[attr-defined]
    catalog_slugs = {item["slug"] for item in (await client.get("/v1/catalog")).json()["items"]}
    assert "default-unlisted" in catalog_slugs


async def test_admin_only_directory_blocks_public_self_listing(
    client: httpx.AsyncClient, seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "allow_public_self_listing", False)

    denied_create = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="blocked-self-list", is_public_listed=True),
        headers=bearer(seeded),
    )
    assert denied_create.status_code == 403

    created = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug="unlisted-ok"),
        headers=bearer(seeded),
    )
    assert created.status_code == 201
    ep_id = created.json()["id"]
    assert created.json()["is_public_listed"] is False

    denied_patch = await client.patch(
        f"/v1/endpoints/{ep_id}",
        json={"is_public_listed": True},
        headers=bearer(seeded),
    )
    assert denied_patch.status_code == 403

    still_ok = await client.patch(
        f"/v1/endpoints/{ep_id}",
        json={"is_public_listed": False},
        headers=bearer(seeded),
    )
    assert still_ok.status_code == 200
    assert (await client.get("/p/unlisted-ok")).status_code == 402
