"""Dynamic Testnet 10 transaction examples in public directory and catalog listings."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from kaspa import PrivateKey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import api_routes, catalog_schemas, directory_playground, openapi_discovery
from app.catalog_schemas import listing_example_url, public_gateway_base_url
from app.config import Settings, get_settings
from tests.conftest import Upstream, seed_endpoint
from tests.test_directory_playground_demo_tx import Indexer

STATIC = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8"
MAINNET = "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"
DYNAMIC = "a1" * 32
SLUGS = ("kaspa-tx", "kaspa-tx-decode", "kcc20-decode")
LISTS = ("/v1/directory", "/v1/catalog", "/.well-known/x402")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    now = [1000.0]
    monkeypatch.setattr(directory_playground, "_demo_tx_cache", directory_playground._DemoTxCache())
    monkeypatch.setattr(directory_playground, "_demo_clock", lambda: now[0])
    openapi_discovery.clear_discovery_cache()
    yield now
    openapi_discovery.clear_discovery_cache()


def use_network(monkeypatch: pytest.MonkeyPatch, network: str) -> Settings:
    settings = get_settings().model_copy(update={"kaspa_network": network})
    for module in (api_routes, directory_playground, openapi_discovery):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    return settings


@pytest.fixture
async def listings(sessionmaker: async_sessionmaker[AsyncSession], clock: list[float]) -> AsyncIterator[None]:
    for index, slug in enumerate((*SLUGS, "weather", "merchant-custom-api")):
        address = PrivateKey(f"{index + 32:02x}" * 32).to_address("testnet").to_string()
        await seed_endpoint(sessionmaker, slug=slug, address=address)
    yield


def expected(slug: str, tx_id: str, settings: Settings) -> str:
    base = f"{public_gateway_base_url(settings)}/p/{slug}"
    if slug == "kaspa-tx":
        return f"{base}?txid={tx_id}"
    return f"{base}?tx_id={tx_id}"


async def clear_snapshots(app: FastAPI) -> None:
    await app.state.redis.delete(api_routes.DIRECTORY_CACHE_KEY, api_routes.CATALOG_CACHE_KEY)
    openapi_discovery.clear_discovery_cache()


async def get_json(client: httpx.AsyncClient, path: str) -> dict[str, Any]:
    response = await client.get(path)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def assert_all_listings(client: httpx.AsyncClient, tx_id: str, settings: Settings) -> None:
    for path in LISTS:
        body = await get_json(client, path)
        entries = {item["slug"]: item for item in body["endpoints" if path == "/v1/directory" else "items"]}
        for slug in SLUGS:
            assert entries[slug]["example_url"] == expected(slug, tx_id, settings), path
        for slug in ("weather", "merchant-custom-api"):
            assert entries[slug]["example_url"] == listing_example_url(slug, settings), path
    for slug in SLUGS:
        item = await get_json(client, f"/v1/catalog/{slug}")
        assert item["example_url"] == expected(slug, tx_id, settings)
    document = await get_json(client, "/openapi.json")
    for slug in SLUGS:
        operation = document["paths"][f"/p/{slug}"]["get"]
        assert operation["x-kasgate-example-url"] == expected(slug, tx_id, settings)


@pytest.mark.usefixtures("listings")
async def test_testnet_examples_use_dynamic_transaction_once_per_request(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, upstream: Upstream
) -> None:
    settings = use_network(monkeypatch, "kaspa:testnet-10")
    lookup = AsyncMock(return_value=DYNAMIC)
    monkeypatch.setattr(directory_playground, "_lookup_testnet_demo_tx", lookup)
    resolver = AsyncMock(wraps=directory_playground.listing_demo_tx)
    monkeypatch.setattr(directory_playground, "listing_demo_tx", resolver)

    requests = 0
    for path in (*LISTS, "/v1/catalog/kaspa-tx", "/openapi.json"):
        await clear_snapshots(app)
        before = resolver.await_count
        await get_json(client, path)
        requests += 1
        assert resolver.await_count - before == 1, path
    assert requests == 5

    await clear_snapshots(app)
    await assert_all_listings(client, DYNAMIC, settings)
    assert lookup.await_count == 1
    assert upstream.requests == []

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        assert await directory_playground.resolve_demo_query_for("kaspa-tx", settings, http) == {"txid": DYNAMIC}
    assert lookup.await_count == 1


@pytest.mark.usefixtures("listings")
@pytest.mark.parametrize("failure", ["error", "missing", "raises", "invalid"])
async def test_failed_lookup_uses_static_transaction(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    settings = use_network(monkeypatch, "kaspa:testnet-10")
    if failure == "raises":
        lookup = AsyncMock(side_effect=RuntimeError("resolver unavailable"))
        monkeypatch.setattr(directory_playground, "_testnet_demo_tx", lookup)
    elif failure == "invalid":
        lookup = AsyncMock(return_value="not-a-transaction")
        monkeypatch.setattr(directory_playground, "_testnet_demo_tx", lookup)
    elif failure == "error":
        lookup = AsyncMock(side_effect=httpx.ConnectError("indexer unavailable"))
        monkeypatch.setattr(directory_playground, "_lookup_testnet_demo_tx", lookup)
    else:
        lookup = AsyncMock(return_value=None)
        monkeypatch.setattr(directory_playground, "_lookup_testnet_demo_tx", lookup)

    directory = await get_json(client, "/v1/directory")
    entries = {item["slug"]: item for item in directory["endpoints"]}
    for slug in SLUGS:
        assert entries[slug]["example_url"] == expected(slug, STATIC, settings)
    assert lookup.await_count == 1
    await clear_snapshots(app)
    await assert_all_listings(client, STATIC, settings)


@pytest.mark.usefixtures("listings")
async def test_slow_lookup_returns_static_and_later_uses_shared_cache(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = use_network(monkeypatch, "kaspa:testnet-10")
    release = asyncio.Event()
    calls = 0

    async def slow(http: httpx.AsyncClient) -> str:
        nonlocal calls
        calls += 1
        await release.wait()
        return DYNAMIC

    monkeypatch.setattr(directory_playground, "_lookup_testnet_demo_tx", slow)
    monkeypatch.setattr(directory_playground, "_DEMO_LISTING_WAIT_SECONDS", 0.02)
    try:
        directory = await asyncio.wait_for(get_json(client, "/v1/directory"), timeout=5)
        entries = {item["slug"]: item for item in directory["endpoints"]}
        assert entries["kaspa-tx"]["example_url"] == expected("kaspa-tx", STATIC, settings)

        # A refresh that already exceeded the wait does not delay any further response.
        monkeypatch.setattr(directory_playground, "_DEMO_LISTING_WAIT_SECONDS", 60)
        item = await asyncio.wait_for(get_json(client, "/v1/catalog/kcc20-decode"), timeout=5)
        assert item["example_url"] == expected("kcc20-decode", STATIC, settings)
        assert calls == 1
    finally:
        release.set()
        task = directory_playground._demo_tx_cache.listing_refresh
        if task is not None:
            await task

    await clear_snapshots(app)
    await assert_all_listings(client, DYNAMIC, settings)
    assert calls == 1


@pytest.mark.usefixtures("listings")
async def test_mainnet_examples_are_unchanged(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, upstream: Upstream
) -> None:
    settings = use_network(monkeypatch, "kaspa:mainnet")
    resolver = AsyncMock(side_effect=AssertionError("Mainnet must not resolve a Testnet transaction"))
    monkeypatch.setattr(directory_playground, "listing_demo_tx", resolver)
    monkeypatch.setattr(directory_playground, "_testnet_demo_tx", resolver)
    # Even a warm Testnet cache must not affect Mainnet.
    directory_playground._demo_tx_cache.tx_id = DYNAMIC
    directory_playground._demo_tx_cache.expires_at = float("inf")

    await assert_all_listings(client, MAINNET, settings)
    resolver.assert_not_awaited()
    assert upstream.requests == []
    for slug in SLUGS:
        assert listing_example_url(slug, settings, demo_tx_id=DYNAMIC) == listing_example_url(slug, settings)
    assert catalog_schemas.example_query_for("kaspa-tx", settings, DYNAMIC) == {"txid": MAINNET}

    manifest = await get_json(client, "/v1/directory")
    assert manifest["network"] == "kaspa:mainnet"
    assert await app.state.redis.get(api_routes.DIRECTORY_CACHE_KEY)


@pytest.mark.usefixtures("listings")
async def test_directory_makes_one_shared_indexer_lookup(
    client: httpx.AsyncClient, app: FastAPI, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = use_network(monkeypatch, "kaspa:testnet-10")
    indexer = Indexer()
    previous = app.state.http_client
    async with httpx.AsyncClient(transport=httpx.MockTransport(indexer)) as lookup:
        app.state.http_client = lookup
        try:
            await assert_all_listings(client, DYNAMIC, settings)
            # One lookup consists of one history request and one verification request, for all listings.
            paths = [request.url.path for request in indexer.requests]
            assert len(paths) == 2
            assert sum(path.endswith("/full-transactions") for path in paths) == 1

            await clear_snapshots(app)
            clock[0] += directory_playground.DEMO_TX_CACHE_TTL_SECONDS - 1
            await assert_all_listings(client, DYNAMIC, settings)
            assert len(indexer.requests) == 2

            await clear_snapshots(app)
            clock[0] += 1
            indexer.fail = True
            await assert_all_listings(client, STATIC, settings)
            assert len(indexer.requests) == 3
        finally:
            app.state.http_client = previous


async def test_directory_without_transaction_listings_makes_no_lookup(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_network(monkeypatch, "kaspa:testnet-10")
    await seed_endpoint(sessionmaker, slug="weather")
    resolver = AsyncMock(side_effect=AssertionError("unexpected lookup"))
    monkeypatch.setattr(directory_playground, "_testnet_demo_tx", resolver)
    for path in LISTS:
        await get_json(client, path)
    resolver.assert_not_awaited()


def test_stored_example_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = use_network(monkeypatch, "kaspa:testnet-10")
    stored = "https://example.com/custom"
    assert listing_example_url("kaspa-tx", settings, stored, demo_tx_id=DYNAMIC) == stored
