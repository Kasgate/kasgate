"""search_catalog(min_score=...): query param, client-side filter, null scores, invalid values."""

from __future__ import annotations

from typing import Any

import httpx
from mcp import Client
from sdk_helpers import FakeGateway
from test_mcp_server import KAS, MIN_PRICE, PRICE, make_server, structured

UPDATED = "2026-12-03T09:00:00.000Z"
SEEN: list[dict[str, str]] = []

BASE = {
    "name": "API",
    "description": "desc",
    "methods": ["GET"],
    "price_sompi": PRICE,
    "network": "kaspa:testnet-10",
    "schemes": ["kaspa-exact-v1"],
    "input_schema": None,
}


def reputation(score: int | None) -> dict[str, Any]:
    return {
        "score": score,
        "success_rate": None if score is None else 0.95,
        "paid_calls_30d": 0 if score is None else 40,
        "distinct_payers_30d": 0 if score is None else 8,
        "tenure_days": 0 if score is None else 30,
        "updated_at": UPDATED,
    }


def item(
    slug: str, score: int | None, *, include_reputation: bool = True
) -> dict[str, Any]:
    payload = {
        **BASE,
        "slug": slug,
        "name": slug,
        "paid_url": f"http://gateway.test/p/{slug}",
    }
    if slug == "cheap":
        payload["price_sompi"] = MIN_PRICE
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
# Gateway PR #30 catalog item shape (category, agent_roles, seller, plus ignored extras).
ITEMS[0].update(
    {
        "category": "dev-tools",
        "agent_roles": ["coding", "data"],
        "pricing_mode": "flat",
        "prepaid_only": False,
        "free_trial_calls": 0,
        "seller": {"display_name": "Acme", "reputation": ITEMS[0]["reputation"]},
        "upstream_url": "https://secret.example",
    }
)

CATALOG = {
    "catalog_version": 1,
    "x402_version": 2,
    "scheme": "kaspa-exact-v1",
    "asset": "KAS",
    "network": "kaspa:testnet-10",
    "gateway_base_url": "http://gateway.test",
    "items": ITEMS,
    "next_cursor": None,
    "limit": 50,
}


def gateway(_fake: FakeGateway):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/directory":
            return httpx.Response(
                200,
                json={
                    "manifest_version": 1,
                    "network": "kaspa:testnet-10",
                    "min_output_sompi": 20_000_000,
                    "endpoints": [],
                },
            )
        if request.url.path == "/v1/catalog":
            SEEN.append(dict(request.url.params))
            # Intentionally do not filter: the MCP tool must apply min_score client-side.
            return httpx.Response(
                200, json={**CATALOG, "limit": int(request.url.params.get("limit", 50))}
            )
        return httpx.Response(404, json={"detail": "not found"})

    return handler


def slugs(payload: dict[str, Any]) -> list[str]:
    return [item["slug"] for item in payload["items"]]


async def test_search_catalog_min_score_includes_above_and_equal_excludes_below_and_null() -> (
    None
):
    SEEN.clear()
    server, _ = make_server(FakeGateway())
    # Swap the catalog transport by rebuilding around the reputation gateway.
    from kasgate_client import KasGateClient
    from kasgate_mcp import Config, build_server
    from sdk_helpers import PAYER_KEY, make_utxo, static_utxos
    from test_mcp_server import KAS as K

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(gateway(FakeGateway())),
        base_url="http://gateway.test",
    )
    buyer = KasGateClient(
        PAYER_KEY,
        max_price_sompi=20 * K,
        utxo_provider=static_utxos([make_utxo(0, 500 * K)]),
        http_client=http,
    )
    cfg = Config(
        gateway_url="http://gateway.test",
        buyer_private_key=PAYER_KEY,
        max_price_sompi=20 * K,
        session_budget_sompi=20 * K,
    )
    server = build_server(cfg, http_client=http, buyer=buyer)
    async with Client(server) as client:
        found = structured(await client.call_tool("search_catalog", {"min_score": 50}))
    assert slugs(found) == ["high", "exact"]
    assert SEEN and SEEN[0]["min_score"] == "50"


async def test_search_catalog_without_min_score_includes_null_and_missing() -> None:
    SEEN.clear()
    from kasgate_client import KasGateClient
    from kasgate_mcp import Config, build_server
    from sdk_helpers import PAYER_KEY, make_utxo, static_utxos

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(gateway(FakeGateway())),
        base_url="http://gateway.test",
    )
    buyer = KasGateClient(
        PAYER_KEY,
        max_price_sompi=20 * KAS,
        utxo_provider=static_utxos([make_utxo(0, 500 * KAS)]),
        http_client=http,
    )
    cfg = Config(
        gateway_url="http://gateway.test",
        buyer_private_key=PAYER_KEY,
        max_price_sompi=20 * KAS,
        session_budget_sompi=20 * KAS,
    )
    server = build_server(cfg, http_client=http, buyer=buyer)
    async with Client(server) as client:
        found = structured(await client.call_tool("search_catalog", {}))
    assert slugs(found) == ["high", "exact", "low", "newbie", "missing"]
    assert "min_score" not in SEEN[0]


async def test_search_catalog_rejects_invalid_min_score() -> None:
    SEEN.clear()
    from kasgate_client import KasGateClient
    from kasgate_mcp import Config, build_server
    from sdk_helpers import PAYER_KEY, make_utxo, static_utxos

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(gateway(FakeGateway())),
        base_url="http://gateway.test",
    )
    buyer = KasGateClient(
        PAYER_KEY,
        max_price_sompi=20 * KAS,
        utxo_provider=static_utxos([make_utxo(0, 500 * KAS)]),
        http_client=http,
    )
    cfg = Config(
        gateway_url="http://gateway.test",
        buyer_private_key=PAYER_KEY,
        max_price_sompi=20 * KAS,
        session_budget_sompi=20 * KAS,
    )
    server = build_server(cfg, http_client=http, buyer=buyer)
    async with Client(server) as client:
        for bad in (101, -1, 50.5):
            result = await client.call_tool("search_catalog", {"min_score": bad})
            assert result.is_error, bad
    assert SEEN == []


async def test_search_catalog_preserves_pr30_catalog_fields() -> None:
    SEEN.clear()
    from kasgate_client import KasGateClient
    from kasgate_mcp import Config, build_server
    from sdk_helpers import PAYER_KEY, make_utxo, static_utxos

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(gateway(FakeGateway())),
        base_url="http://gateway.test",
    )
    buyer = KasGateClient(
        PAYER_KEY,
        max_price_sompi=20 * KAS,
        utxo_provider=static_utxos([make_utxo(0, 500 * KAS)]),
        http_client=http,
    )
    cfg = Config(
        gateway_url="http://gateway.test",
        buyer_private_key=PAYER_KEY,
        max_price_sompi=20 * KAS,
        session_budget_sompi=20 * KAS,
    )
    server = build_server(cfg, http_client=http, buyer=buyer)
    async with Client(server) as client:
        found = structured(await client.call_tool("search_catalog", {"min_score": 80}))
    assert slugs(found) == ["high"]
    high = found["items"][0]
    assert high["category"] == "dev-tools"
    assert high["agent_roles"] == ["coding", "data"]
    assert high["seller"]["display_name"] == "Acme"
    assert high["reputation"]["score"] == 90
    assert high["upstream_url"] == "https://secret.example"
