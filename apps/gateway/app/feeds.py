"""Paid-feed upstreams served by the gateway itself (GET /internal/feeds/*).

A feed is only reachable with the shared FEED_SECRET header, which KasGate injects as the feed endpoint's upstream
header. Direct callers get a plain 404, so the data is sold through /p/{slug} only.
"""

import hmac
import logging
from datetime import UTC, datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import get_settings
from app.deps import get_http_client, get_redis

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/feeds", tags=["internal"], include_in_schema=False)

FEED_SECRET_HEADER = "X-KasGate-Feed-Secret"
KAS_PRICE_CACHE_KEY = "kasgate:feed:kas-price:v1"
KAS_PRICE_CACHE_TTL_SECONDS = 30
FEED_FETCH_TIMEOUT_SECONDS = 8.0
COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
BINANCE_URL = "https://api.binance.com/api/v3/ticker/24hr"

PositiveUsd = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Change24h = Annotated[float, Field(allow_inf_nan=False)]


class KasPriceFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: Literal["KAS"] = "KAS"
    usd: PositiveUsd
    usd_24h_change: Change24h | None
    source: Literal["coingecko", "binance"]
    fetched_at: datetime


class _CoinGeckoQuote(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usd: PositiveUsd
    usd_24h_change: Change24h | None = None


class _CoinGeckoReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kaspa: _CoinGeckoQuote


class _BinanceReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    lastPrice: PositiveUsd
    priceChangePercent: Change24h


async def _from_coingecko(client: httpx.AsyncClient) -> KasPriceFeed:
    response = await client.get(
        COINGECKO_URL,
        params={"ids": "kaspa", "vs_currencies": "usd", "include_24hr_change": "true"},
        timeout=FEED_FETCH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    quote = _CoinGeckoReply.model_validate_json(response.content).kaspa
    return KasPriceFeed(
        usd=quote.usd, usd_24h_change=quote.usd_24h_change, source="coingecko", fetched_at=datetime.now(UTC)
    )


async def _from_binance(client: httpx.AsyncClient) -> KasPriceFeed:
    response = await client.get(BINANCE_URL, params={"symbol": "KASUSDT"}, timeout=FEED_FETCH_TIMEOUT_SECONDS)
    response.raise_for_status()
    reply = _BinanceReply.model_validate_json(response.content)
    return KasPriceFeed(
        usd=reply.lastPrice, usd_24h_change=reply.priceChangePercent, source="binance", fetched_at=datetime.now(UTC)
    )


async def fetch_kas_price(client: httpx.AsyncClient) -> KasPriceFeed:
    """CoinGecko first, Binance as the fallback. Raises LookupError when neither source answers."""
    for source in (_from_coingecko, _from_binance):
        try:
            return await source(client)
        except (httpx.HTTPError, ValidationError, ValueError):
            logger.warning("kas price source %s failed", source.__name__, exc_info=True)
    raise LookupError("no KAS price source is available")


def require_feed_secret(
    presented: Annotated[str | None, Header(alias=FEED_SECRET_HEADER)] = None,
) -> None:
    secret = get_settings().feed_secret
    if secret is None or presented is None:
        raise HTTPException(status_code=404, detail="Not Found")
    if not hmac.compare_digest(presented.encode("utf-8"), secret.get_secret_value().encode("utf-8")):
        raise HTTPException(status_code=404, detail="Not Found")


@router.get("/kas-price", response_model=KasPriceFeed, dependencies=[Depends(require_feed_secret)])
async def kas_price(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> KasPriceFeed:
    try:
        cached = await redis.get(KAS_PRICE_CACHE_KEY)
    except RedisError:
        logger.warning("kas price cache read failed", exc_info=True)
        cached = None
    if isinstance(cached, str | bytes) and cached:
        try:
            return KasPriceFeed.model_validate_json(cached)
        except ValidationError:
            logger.warning("kas price cache held an invalid entry", exc_info=True)
    try:
        feed = await fetch_kas_price(client)
    except LookupError as exc:
        raise HTTPException(status_code=503, detail="price sources are unavailable") from exc
    try:
        await redis.set(KAS_PRICE_CACHE_KEY, feed.model_dump_json(), ex=KAS_PRICE_CACHE_TTL_SECONDS)
    except RedisError:
        logger.warning("kas price cache write failed", exc_info=True)
    return feed
