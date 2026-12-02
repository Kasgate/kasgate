"""Internal paid-feed upstreams: secret-gated, cached, node with a public-API fallback (no network)."""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.config import get_settings
from app.feeds import (
    FEED_AUTH_HEADER,
    KAS_PRICE_CACHE_KEY,
    KASPA_NETWORK_CACHE_KEY,
    KaspaAddressFeed,
    KaspaNetworkFeed,
    KasPriceFeed,
    address_cache_key,
)
from app.payments import RpcUnavailableError
from tests.conftest import TREASURY, Upstream

SECRET = "feed-secret-0123456789abcdef0123456789abcdef"
COINGECKO = {"kaspa": {"usd": 0.0523, "usd_24h_change": -2.5}}
BINANCE = {"symbol": "KASUSDT", "lastPrice": "0.05210000", "priceChangePercent": "-1.800"}
ADDRESS = TREASURY
PUBLIC_DAG = {
    "networkName": "kaspa-testnet-10",
    "blockCount": "1246259",
    "headerCount": "1246259",
    "tipHashes": ["aa" * 32],
    "difficulty": 1844483.9320660015,
    "pastMedianTime": "1796178935510",
    "virtualParentHashes": ["bb" * 32],
    "pruningPointHash": "cc" * 32,
    "virtualDaaScore": "638437168",
    "sink": "dd" * 32,
}
PUBLIC_SUPPLY = {"circulatingSupply": "2713955660952643275", "maxSupply": "2900000000000000000"}
PUBLIC_HASHRATE = {"hashrate": 3.6885099777450506e-05}
PUBLIC_BALANCE = {"address": ADDRESS, "balance": 150_000_000}
PUBLIC_UTXO_COUNT = {"count": 2}
NODE_NETWORK = KaspaNetworkFeed(
    network="kaspa:testnet-10",
    block_count=100,
    daa_score=200,
    hashrate_hs=12345.0,
    circulating_supply_kas=Decimal("42.5"),
    difficulty=99.5,
    fetched_at="2026-12-02T02:00:00+00:00",
)
NODE_ADDRESS = KaspaAddressFeed(
    address=ADDRESS,
    balance_kas=Decimal("1.5"),
    utxo_count=3,
    fetched_at="2026-12-02T02:00:00+00:00",
)


@pytest.fixture(autouse=True)
def feed_secret(monkeypatch: pytest.MonkeyPatch) -> Any:
    with monkeypatch.context() as scoped:
        scoped.setenv("FEED_SECRET", SECRET)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _headers() -> dict[str, str]:
    return {FEED_AUTH_HEADER: SECRET}


def _price_handler(upstream: Upstream, *, coingecko: Any = COINGECKO, binance: Any = BINANCE) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.coingecko.com":
            return httpx.Response(200, json=coingecko) if coingecko is not None else httpx.Response(429)
        if request.url.host == "api.binance.com":
            return httpx.Response(200, json=binance) if binance is not None else httpx.Response(500)
        return httpx.Response(404)

    upstream.handler = handle


def _public_handler(
    upstream: Upstream,
    *,
    dag: Any = PUBLIC_DAG,
    supply: Any = PUBLIC_SUPPLY,
    hashrate: Any = PUBLIC_HASHRATE,
    balance: Any = PUBLIC_BALANCE,
    utxo_count: Any = PUBLIC_UTXO_COUNT,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        from urllib.parse import unquote

        path = unquote(request.url.path)
        if request.url.host != "api-tn10.kaspa.org":
            return httpx.Response(404)
        if path == "/info/blockdag":
            return httpx.Response(200, json=dag) if dag is not None else httpx.Response(500)
        if path == "/info/coinsupply":
            return httpx.Response(200, json=supply) if supply is not None else httpx.Response(500)
        if path == "/info/hashrate":
            return httpx.Response(200, json=hashrate) if hashrate is not None else httpx.Response(500)
        if path == f"/addresses/{ADDRESS}/balance":
            return httpx.Response(200, json=balance) if balance is not None else httpx.Response(500)
        if path == f"/addresses/{ADDRESS}/utxos/count":
            return httpx.Response(200, json=utxo_count) if utxo_count is not None else httpx.Response(500)
        return httpx.Response(404)

    upstream.handler = handle


async def _raise_node(_node: Any, *_args: Any) -> Any:
    raise RpcUnavailableError("node is down")


@pytest.fixture
def node_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    async def network(_node: Any) -> KaspaNetworkFeed:
        return NODE_NETWORK

    async def address(_node: Any, _address: str) -> KaspaAddressFeed:
        return NODE_ADDRESS

    monkeypatch.setattr("app.feeds._network_from_node", network)
    monkeypatch.setattr("app.feeds._address_from_node", address)


@pytest.fixture
def node_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.feeds._network_from_node", _raise_node)
    monkeypatch.setattr("app.feeds._address_from_node", _raise_node)


async def test_feed_requires_the_shared_secret(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _price_handler(upstream)
    assert (await client.get("/internal/feeds/kas-price")).status_code == 404
    assert (await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: "wrong"})).status_code == 404
    assert upstream.requests == []


async def test_feed_is_disabled_without_a_configured_secret(
    client: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FEED_SECRET")
    get_settings.cache_clear()
    response = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert response.status_code == 404


async def test_feed_returns_a_strict_price_and_caches_it(
    client: httpx.AsyncClient, upstream: Upstream, redis: Any
) -> None:
    _price_handler(upstream)
    first = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert first.status_code == 200, first.text
    feed = KasPriceFeed.model_validate(first.json())
    assert (feed.symbol, feed.usd, feed.usd_24h_change, feed.source) == ("KAS", 0.0523, -2.5, "coingecko")
    assert set(first.json()) == {"symbol", "usd", "usd_24h_change", "source", "fetched_at"}
    assert json.loads(await redis.get(KAS_PRICE_CACHE_KEY))["usd"] == 0.0523
    calls = len(upstream.requests)
    second = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert second.json() == first.json()
    assert len(upstream.requests) == calls


async def test_feed_falls_back_to_binance_then_503(client: httpx.AsyncClient, upstream: Upstream, redis: Any) -> None:
    _price_handler(upstream, coingecko=None)
    response = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert response.status_code == 200 and response.json()["source"] == "binance"
    assert response.json()["usd"] == 0.0521 and response.json()["usd_24h_change"] == -1.8

    await redis.delete(KAS_PRICE_CACHE_KEY)
    _price_handler(upstream, coingecko={"kaspa": {"usd": "oops"}}, binance=None)
    failed = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert failed.status_code == 503


async def test_network_and_address_feeds_require_the_shared_secret(
    client: httpx.AsyncClient, upstream: Upstream, node_ok: None
) -> None:
    _public_handler(upstream)
    for path in ("/internal/feeds/kaspa-network", f"/internal/feeds/kaspa-address?address={ADDRESS}"):
        assert (await client.get(path)).status_code == 404
        assert (await client.get(path, headers={FEED_AUTH_HEADER: "wrong"})).status_code == 404
    assert upstream.requests == []


async def test_network_feed_returns_node_data_and_caches_it(
    client: httpx.AsyncClient, upstream: Upstream, redis: Any, node_ok: None
) -> None:
    _public_handler(upstream)
    first = await client.get("/internal/feeds/kaspa-network", headers=_headers())
    assert first.status_code == 200, first.text
    feed = KaspaNetworkFeed.model_validate(first.json())
    assert (feed.network, feed.block_count, feed.daa_score, feed.hashrate_hs) == (
        "kaspa:testnet-10",
        100,
        200,
        12345.0,
    )
    assert feed.circulating_supply_kas == Decimal("42.5")
    assert feed.difficulty == 99.5
    assert set(first.json()) == {
        "network",
        "block_count",
        "daa_score",
        "hashrate_hs",
        "circulating_supply_kas",
        "difficulty",
        "fetched_at",
    }
    assert first.json()["circulating_supply_kas"] == "42.5"
    assert json.loads(await redis.get(KASPA_NETWORK_CACHE_KEY))["block_count"] == 100
    calls = len(upstream.requests)
    second = await client.get("/internal/feeds/kaspa-network", headers=_headers())
    assert second.json() == first.json()
    assert len(upstream.requests) == calls


async def test_network_feed_falls_back_to_public_api_then_503(
    client: httpx.AsyncClient, upstream: Upstream, redis: Any, node_down: None
) -> None:
    _public_handler(upstream)
    response = await client.get("/internal/feeds/kaspa-network", headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["network"] == "kaspa:testnet-10"
    assert body["block_count"] == 1_246_259
    assert body["daa_score"] == 638_437_168
    assert body["difficulty"] == 1844483.9320660015
    assert body["circulating_supply_kas"] == "27139556609.52643275"
    assert body["hashrate_hs"] == pytest.approx(3.6885099777450506e-05 * 1_000_000_000_000)

    await redis.delete(KASPA_NETWORK_CACHE_KEY)
    _public_handler(upstream, dag=None, supply=None, hashrate=None)
    failed = await client.get("/internal/feeds/kaspa-network", headers=_headers())
    assert failed.status_code == 503
    assert failed.json()["detail"] == "network sources are unavailable"


async def test_address_feed_returns_node_data_and_caches_it(
    client: httpx.AsyncClient, upstream: Upstream, redis: Any, node_ok: None
) -> None:
    _public_handler(upstream)
    first = await client.get(f"/internal/feeds/kaspa-address?address={ADDRESS}", headers=_headers())
    assert first.status_code == 200, first.text
    feed = KaspaAddressFeed.model_validate(first.json())
    assert (feed.address, feed.balance_kas, feed.utxo_count) == (ADDRESS, Decimal("1.5"), 3)
    assert set(first.json()) == {"address", "balance_kas", "utxo_count", "fetched_at"}
    assert first.json()["balance_kas"] == "1.5"
    assert json.loads(await redis.get(address_cache_key(ADDRESS)))["utxo_count"] == 3
    calls = len(upstream.requests)
    second = await client.get(f"/internal/feeds/kaspa-address?address={ADDRESS}", headers=_headers())
    assert second.json() == first.json()
    assert len(upstream.requests) == calls


async def test_address_feed_falls_back_to_public_api_then_503(
    client: httpx.AsyncClient, upstream: Upstream, redis: Any, node_down: None
) -> None:
    _public_handler(upstream)
    response = await client.get(f"/internal/feeds/kaspa-address?address={ADDRESS}", headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["address"] == ADDRESS
    assert body["balance_kas"] == "1.5"
    assert body["utxo_count"] == 2

    await redis.delete(address_cache_key(ADDRESS))
    _public_handler(upstream, balance=None, utxo_count=None)
    failed = await client.get(f"/internal/feeds/kaspa-address?address={ADDRESS}", headers=_headers())
    assert failed.status_code == 503
    assert failed.json()["detail"] == "address sources are unavailable"


async def test_address_feed_rejects_an_invalid_address(
    client: httpx.AsyncClient, upstream: Upstream, node_ok: None
) -> None:
    _public_handler(upstream)
    missing = await client.get("/internal/feeds/kaspa-address", headers=_headers())
    assert missing.status_code == 422
    garbage = await client.get("/internal/feeds/kaspa-address?address=not-an-address", headers=_headers())
    assert garbage.status_code == 422
    # Valid checksummed mainnet prefix is rejected on testnet-10.
    mainnet = "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"
    wrong_network = await client.get(f"/internal/feeds/kaspa-address?address={mainnet}", headers=_headers())
    assert wrong_network.status_code == 422
    # TREASURY with a flipped character fails the checksum.
    broken = ADDRESS[:-1] + ("q" if ADDRESS[-1] != "q" else "p")
    checksum = await client.get(f"/internal/feeds/kaspa-address?address={broken}", headers=_headers())
    assert checksum.status_code == 422
    assert upstream.requests == []
