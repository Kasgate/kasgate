"""Public agent listings distinguish callable agents from profile-only agents."""

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Endpoint
from app.openapi_discovery import clear_discovery_cache
from tests.conftest import MERCHANT_KEY, bearer, login, register
from tests.test_agent_listings import agent_body, create


@pytest.mark.parametrize("chargeable", [False, True])
async def test_public_agent_chargeable_flag(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    chargeable: bool,
) -> None:
    await register(client, MERCHANT_KEY)
    owner = bearer((await login(client, MERCHANT_KEY)).session_token)
    upstream = "https://api.upstream.test/private-agent-origin"
    extra: dict[str, Any] = {"upstream_url": upstream} if chargeable else {}
    created = await create(client, owner, agent_body(**extra))
    slug = created["slug"]

    async def entries() -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for path, key in (
            ("/v1/directory", "endpoints"),
            ("/v1/catalog", "items"),
            ("/.well-known/x402", "items"),
        ):
            response = await client.get(path)
            assert response.status_code == 200, response.text
            assert upstream not in response.text
            result.append(next(item for item in response.json()[key] if item["slug"] == slug))
        response = await client.get(f"/v1/catalog/{slug}")
        assert response.status_code == 200, response.text
        assert upstream not in response.text
        result.append(response.json())
        return result

    for item in await entries():
        assert item["chargeable"] is chargeable
        assert "upstream_url" not in item
        if chargeable:
            assert item["price_sompi"] == 60_000_000
            assert item["price_kas"] is not None
            assert item["example_url"]
        else:
            for field in ("price_sompi", "price_kas", "price_usd_micros", "price_usd", "channel_price_sompi"):
                assert item[field] is None
            assert item["example_url"] is None

    clear_discovery_cache()
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    assert upstream not in response.text
    document = response.json()
    if chargeable:
        operation = document["paths"][f"/p/{slug}"]["get"]
        assert operation["x-kasgate-chargeable"] is True
        assert operation["x-payment-info"]
        assert operation["x-kasgate-example-url"]
    else:
        assert f"/p/{slug}" not in document["paths"]
        assert document["x-kasgate-agent-profiles"] == [
            {
                "slug": slug,
                "name": created["name"],
                "description": created["description"],
                "listing_type": "agent",
                "agent": created["agent"],
                "chargeable": False,
            }
        ]
        assert "no-store" in response.headers["cache-control"]

        updated = await client.patch(f"/v1/endpoints/{created['id']}", headers=owner, json={"upstream_url": upstream})
        assert updated.status_code == 200, updated.text
        assert all(item["chargeable"] is True for item in await entries())
        document = (await client.get("/openapi.json")).json()
        assert f"/p/{slug}" in document["paths"]
        assert "x-kasgate-agent-profiles" not in document

    private_profile = await create(client, owner, agent_body("Another profile"))
    clear_discovery_cache()
    assert private_profile["slug"] in (await client.get("/openapi.json")).text
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint).where(Endpoint.slug.in_([slug, private_profile["slug"]])).values(is_public_listed=False)
        )
        await session.commit()
    discovery = (await client.get("/openapi.json")).json()
    assert slug not in json.dumps(discovery.get("paths", {}))
    assert "x-kasgate-agent-profiles" not in discovery

    api = await create(
        client,
        owner,
        {
            "name": "Regular API",
            "upstream_url": "https://api.upstream.test/v1",
            "price_sompi": 60_000_000,
            "is_public_listed": True,
        },
    )
    directory = (await client.get("/v1/directory")).json()["endpoints"]
    assert "chargeable" not in next(item for item in directory if item["slug"] == api["slug"])
    assert "chargeable" not in (await client.get(f"/v1/catalog/{api['slug']}")).json()
