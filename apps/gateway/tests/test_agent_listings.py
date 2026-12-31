"""Agent listings: seller lifecycle, validation and privacy."""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import api_routes, openapi_discovery
from app.models import Endpoint
from tests.conftest import MERCHANT_KEY, PAYER_KEY, Seed, bearer, login, register


@pytest.fixture
async def owners(client: httpx.AsyncClient) -> tuple[dict[str, str], dict[str, str]]:
    await register(client, MERCHANT_KEY)
    await register(client, PAYER_KEY, display_name="Other merchant")
    first = await login(client, MERCHANT_KEY)
    second = await login(client, PAYER_KEY)
    openapi_discovery.clear_discovery_cache()
    return bearer(first.session_token), bearer(second.session_token)


def agent_body(name: str = "Research Agent", visibility: str = "public", **extra: Any) -> dict[str, Any]:
    return {
        "listing_type": "agent",
        "agent": {
            "name": name,
            "framework": "Custom Python framework",
            "category": "ai",
            "connection_type": "mcp",
            "logo_url": "https://images.example.com/agent.png",
            "description": "Finds and summarizes research.",
        },
        "visibility": visibility,
        **extra,
    }


async def create(client: httpx.AsyncClient, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    response = await client.post("/v1/endpoints", json=body, headers=headers)
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


async def public_texts(client: httpx.AsyncClient) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in (
        "/v1/directory",
        "/v1/catalog",
        "/.well-known/x402",
        "/openapi.json",
        "/.well-known/kasrelay.json",
        "/llms.txt",
    ):
        response = await client.get(path)
        if path not in ("/llms.txt", "/.well-known/kasrelay.json"):
            assert response.status_code == 200, (path, response.text)
        result[path] = response.text
    return result


@pytest.mark.parametrize("connection_type", ["rest", "webhook", "mcp", "a2a"])
async def test_public_agent_is_created_updated_and_published(
    client: httpx.AsyncClient,
    owners: tuple[dict[str, str], dict[str, str]],
    connection_type: str,
) -> None:
    owner, _ = owners
    body = agent_body()
    body["agent"]["connection_type"] = connection_type
    created = await create(client, owner, body)
    assert created["listing_type"] == "agent"
    assert created["agent"] == body["agent"]
    assert created["visibility"] == "public" and created["is_public_listed"] is True
    assert created["upstream_url"] == ""

    directory = (await client.get("/v1/directory")).json()["endpoints"]
    entry = next(item for item in directory if item["slug"] == created["slug"])
    assert entry["listing_type"] == "agent" and entry["agent"] == body["agent"]
    for path in ("/v1/catalog", "/.well-known/x402"):
        items = (await client.get(path)).json()["items"]
        item = next(item for item in items if item["slug"] == created["slug"])
        assert item["listing_type"] == "agent" and item["agent"] == body["agent"]
    catalog = (await client.get(f"/v1/catalog/{created['slug']}")).json()
    assert catalog["agent"] == body["agent"]
    discovery = (await client.get("/openapi.json")).json()
    assert f"/p/{created['slug']}" not in discovery["paths"]
    profile = next(item for item in discovery["x-kasgate-agent-profiles"] if item["slug"] == created["slug"])
    assert profile["listing_type"] == "agent"
    assert profile["agent"] == body["agent"]
    assert profile["chargeable"] is False

    updated = await client.patch(
        f"/v1/endpoints/{created['id']}",
        headers=owner,
        json={"agent": {"name": "Updated Agent", "framework": None, "connection_type": "a2a", "logo_url": None}},
    )
    assert updated.status_code == 200, updated.text
    agent = updated.json()["agent"]
    assert agent["name"] == updated.json()["name"] == "Updated Agent"
    assert agent["framework"] is None and agent["logo_url"] is None
    assert agent["connection_type"] == "a2a"
    assert agent["description"] == body["agent"]["description"]
    refreshed = (await client.get(f"/v1/catalog/{created['slug']}")).json()
    assert refreshed["agent"] == agent

    # A profile without an upstream never issues a payment challenge.
    assert (await client.get(f"/p/{created['slug']}")).status_code == 404
    assert (await client.get(f"/v1/quote/{created['slug']}")).status_code == 404


async def test_existing_api_listings_default_to_api(
    client: httpx.AsyncClient, owners: tuple[dict[str, str], dict[str, str]]
) -> None:
    owner, _ = owners
    created = await create(
        client,
        owner,
        {
            "name": "Weather",
            "slug": "weather-api",
            "upstream_url": "https://api.upstream.test/v1",
            "price_sompi": 60_000_000,
            "is_public_listed": True,
        },
    )
    assert created["listing_type"] == "api"
    assert "agent" not in created and "visibility" not in created
    updated = await client.patch(f"/v1/endpoints/{created['id']}", headers=owner, json={"description": "Still an API"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["listing_type"] == "api"
    directory = (await client.get("/v1/directory")).json()["endpoints"]
    entry = next(item for item in directory if item["slug"] == "weather-api")
    assert entry["listing_type"] == "api" and "agent" not in entry
    catalog = (await client.get("/v1/catalog/weather-api")).json()
    assert catalog["listing_type"] == "api" and "agent" not in catalog
    assert (await client.get("/p/weather-api")).status_code == 402

    missing = await client.post("/v1/endpoints", headers=owner, json={"name": "No upstream", "price_sompi": 60_000_000})
    assert missing.status_code == 422
    rejected = await client.patch(
        f"/v1/endpoints/{created['id']}", headers=owner, json={"agent": {"framework": "Python"}}
    )
    assert rejected.status_code == 422
    rejected = await client.patch(f"/v1/endpoints/{created['id']}", headers=owner, json={"listing_type": "agent"})
    assert rejected.status_code == 422


async def test_private_agent_is_visible_only_to_its_owner(
    client: httpx.AsyncClient,
    app: FastAPI,
    owners: tuple[dict[str, str], dict[str, str]],
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    owner, other = owners
    hidden = await create(
        client,
        owner,
        agent_body(
            "Secret Agent Profile",
            "private",
            upstream_url="https://api.upstream.test/private",
        ),
    )
    assert hidden["visibility"] == "private" and hidden["is_public_listed"] is False
    slug = hidden["slug"]

    async def assert_hidden() -> None:
        for path, text in (await public_texts(client)).items():
            assert slug not in text, path
            assert "Secret Agent Profile" not in text, path
        assert (await client.get(f"/v1/catalog/{slug}")).status_code == 404
        for path in (
            f"/p/{slug}",
            f"/v1/quote/{slug}",
            f"/v1/channels/params?slug={slug}",
        ):
            response = await client.get(path)
            assert response.status_code == 404, (path, response.text)
        trial = await client.post(f"/v1/directory/{slug}/playground-trial", json={})
        assert trial.status_code == 404, trial.text

    await assert_hidden()
    mine = await client.get(f"/v1/endpoints/{hidden['id']}", headers=owner)
    assert mine.status_code == 200 and mine.json()["agent"]["name"] == "Secret Agent Profile"
    listed = await client.get("/v1/endpoints", headers=owner)
    assert hidden["id"] in {item["id"] for item in listed.json()}

    for method in ("GET", "PATCH", "DELETE"):
        response = await client.request(
            method,
            f"/v1/endpoints/{hidden['id']}",
            headers=other,
            json={"visibility": "public"} if method == "PATCH" else None,
        )
        assert response.status_code == 404, (method, response.text)
    assert (await client.get(f"/v1/endpoints/{hidden['id']}")).status_code == 401
    others = await client.get("/v1/endpoints", headers=other)
    assert hidden["id"] not in {item["id"] for item in others.json()}

    published = await client.patch(f"/v1/endpoints/{hidden['id']}", headers=owner, json={"visibility": "public"})
    assert published.status_code == 200, published.text
    assert (await client.get(f"/p/{slug}")).status_code == 402
    for path in (
        "/v1/directory",
        "/v1/catalog",
        f"/v1/catalog/{slug}",
        "/openapi.json",
        "/llms.txt",
    ):
        public = await client.get(path)
        assert public.status_code == 200, (path, public.text)
        assert "no-store" in public.headers["cache-control"], (path, public.headers)
    cached_before: dict[str, str] = {}
    texts = await public_texts(client)
    assert slug in texts["/v1/directory"]
    assert slug in texts["/v1/catalog"]
    for key in (api_routes.DIRECTORY_CACHE_KEY, api_routes.CATALOG_CACHE_KEY):
        value = await app.state.redis.get(key)
        assert value
        cached_before[key] = value

    private = await client.patch(f"/v1/endpoints/{hidden['id']}", headers=owner, json={"visibility": "private"})
    assert private.status_code == 200, private.text
    await assert_hidden()

    # Even if a concurrent reader restored stale snapshots, private agents stay hidden.
    published = await client.patch(f"/v1/endpoints/{hidden['id']}", headers=owner, json={"visibility": "public"})
    assert published.status_code == 200, published.text
    await public_texts(client)
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == slug).values(is_public_listed=False))
        await session.commit()
    for key, value in cached_before.items():
        await app.state.redis.set(key, value, ex=30)
    await assert_hidden()


async def test_default_visibility_and_legacy_visibility_field(
    client: httpx.AsyncClient, owners: tuple[dict[str, str], dict[str, str]]
) -> None:
    owner, _ = owners
    body = agent_body()
    del body["visibility"]
    created = await create(client, owner, body)
    assert created["visibility"] == "private"

    response = await client.patch(f"/v1/endpoints/{created['id']}", headers=owner, json={"is_public_listed": True})
    assert response.status_code == 200, response.text
    assert response.json()["visibility"] == "public"
    conflict = await client.patch(
        f"/v1/endpoints/{created['id']}",
        headers=owner,
        json={"is_public_listed": True, "visibility": "private"},
    )
    assert conflict.status_code == 422

    deleted = await client.delete(f"/v1/endpoints/{created['id']}", headers=owner)
    assert deleted.status_code == 204
    assert (await client.get(f"/v1/catalog/{created['slug']}")).status_code == 404


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", ""),
        ("name", "x" * 121),
        ("framework", "x" * 61),
        ("framework", {"name": "Python"}),
        ("category", "unknown-category"),
        ("connection_type", "grpc"),
        ("connection_type", None),
        ("logo_url", "http://images.example.com/a.png"),
        ("logo_url", "javascript:alert(1)"),
        ("logo_url", "https://localhost/a.png"),
        ("logo_url", "https://127.0.0.1/a.png"),
        ("logo_url", "https://user:pass@images.example.com/a.png"),
        ("description", "x" * 501),
    ],
)
async def test_invalid_agent_fields_are_rejected(
    client: httpx.AsyncClient,
    owners: tuple[dict[str, str], dict[str, str]],
    sessionmaker: async_sessionmaker[AsyncSession],
    field: str,
    value: Any,
) -> None:
    owner, _ = owners
    body = agent_body()
    body["agent"][field] = value
    response = await client.post("/v1/endpoints", headers=owner, json=body)
    assert response.status_code == 422, response.text
    created = await create(client, owner, agent_body())
    patch = await client.patch(f"/v1/endpoints/{created['id']}", headers=owner, json={"agent": {field: value}})
    assert patch.status_code == 422, patch.text
    async with sessionmaker() as session:
        rows = list((await session.execute(select(Endpoint))).scalars())
    assert len(rows) == 1
    assert rows[0].agent == created["agent"]


@pytest.mark.parametrize(
    "extra",
    [
        {"visibility": "unlisted"},
        {"visibility": "private", "is_public_listed": True},
        {"listing_type": "unknown"},
        {"agent": None},
        {"listing_type": "api"},
    ],
)
async def test_invalid_agent_envelopes_are_rejected(
    client: httpx.AsyncClient,
    owners: tuple[dict[str, str], dict[str, str]],
    extra: dict[str, Any],
) -> None:
    owner, _ = owners
    response = await client.post("/v1/endpoints", headers=owner, json=agent_body(**{"name": "Agent"}) | extra)
    assert response.status_code == 422, response.text


async def test_database_defaults_direct_inserts_to_api(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    async with sessionmaker() as session:
        rows = list((await session.execute(select(Endpoint))).scalars())
    assert rows
    assert {row.listing_type for row in rows} == {"api"}
    assert all(row.agent_details is None for row in rows)


async def test_agent_discovery_publishes_payment_metadata_only_when_chargeable(
    client: httpx.AsyncClient, owners: tuple[dict[str, str], dict[str, str]]
) -> None:
    owner, _ = owners
    profile = await create(client, owner, agent_body("Profile Agent"))
    paid = await create(
        client,
        owner,
        agent_body("Paid Agent", upstream_url="https://api.upstream.test/v1", price_sompi=60_000_000),
    )
    openapi_discovery.clear_discovery_cache()
    for path, key in (("/v1/directory", "endpoints"), ("/v1/catalog", "items"), ("/.well-known/x402", "items")):
        entries = {item["slug"]: item for item in (await client.get(path)).json()[key]}
        free_profile = entries[profile["slug"]]
        assert free_profile["chargeable"] is False
        assert free_profile["agent"]["name"] == "Profile Agent"
        assert free_profile.get("bazaar") is None
        assert free_profile.get("maxTimeoutSeconds") is None
        for field in ("price_sompi", "price_kas", "price_usd_micros", "price_usd"):
            assert free_profile[field] is None
        chargeable = entries[paid["slug"]]
        assert chargeable["chargeable"] is True
        assert chargeable["agent"]["name"] == "Paid Agent"
        assert chargeable["price_sompi"] == 60_000_000
        assert chargeable["bazaar"] is not None

    detail = (await client.get(f"/v1/catalog/{profile['slug']}")).json()
    assert detail.get("bazaar") is None and detail["price_sompi"] is None

    document = (await client.get("/openapi.json")).json()
    assert f"/p/{profile['slug']}" not in document["paths"]
    published = next(item for item in document["x-kasgate-agent-profiles"] if item["slug"] == profile["slug"])
    assert not {"price", "x-payment-info", "x-bazaar", "bazaar"} & set(published)
    operation = document["paths"][f"/p/{paid['slug']}"]
    for method in ("get", "post"):
        if method in operation:
            assert operation[method]["x-kasgate-chargeable"] is True
            assert operation[method]["x-kasgate-agent"]["name"] == "Paid Agent"
            assert operation[method]["x-payment-info"]["price"]["currency"] == "KAS"
            assert "x-bazaar" in operation[method]

    response = await client.get(f"/p/{profile['slug']}")
    assert response.status_code == 404
    assert "PAYMENT-REQUIRED" not in response.headers
