"""Internal paid-feed upstream: secret-gated, cached, CoinGecko with a Binance fallback (no network)."""

import json
from typing import Any

import httpx
import pytest

from app.config import get_settings
from app.feeds import FEED_AUTH_HEADER, KAS_PRICE_CACHE_KEY, KasPriceFeed
from tests.conftest import Upstream

SECRET = "feed-secret-0123456789abcdef0123456789abcdef"
COINGECKO = {"kaspa": {"usd": 0.0523, "usd_24h_change": -2.5}}
BINANCE = {"symbol": "KASUSDT", "lastPrice": "0.05210000", "priceChangePercent": "-1.800"}


@pytest.fixture(autouse=True)
def feed_secret(monkeypatch: pytest.MonkeyPatch) -> Any:
    with monkeypatch.context() as scoped:
        scoped.setenv("FEED_SECRET", SECRET)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _handler(upstream: Upstream, *, coingecko: Any = COINGECKO, binance: Any = BINANCE) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.coingecko.com":
            return httpx.Response(200, json=coingecko) if coingecko is not None else httpx.Response(429)
        if request.url.host == "api.binance.com":
            return httpx.Response(200, json=binance) if binance is not None else httpx.Response(500)
        return httpx.Response(404)

    upstream.handler = handle


async def test_feed_requires_the_shared_secret(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _handler(upstream)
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
    _handler(upstream)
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
    _handler(upstream, coingecko=None)
    response = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert response.status_code == 200 and response.json()["source"] == "binance"
    assert response.json()["usd"] == 0.0521 and response.json()["usd_24h_change"] == -1.8

    await redis.delete(KAS_PRICE_CACHE_KEY)
    _handler(upstream, coingecko={"kaspa": {"usd": "oops"}}, binance=None)
    failed = await client.get("/internal/feeds/kas-price", headers={FEED_AUTH_HEADER: SECRET})
    assert failed.status_code == 503
