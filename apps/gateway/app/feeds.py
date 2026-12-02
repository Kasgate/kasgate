"""Paid-feed upstreams served by the gateway itself (GET /internal/feeds/*).

A feed is only reachable with the shared FEED_SECRET header, which KasGate injects as the feed endpoint's upstream
header. Direct callers get a plain 404, so the data is sold through /p/{slug} only.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Protocol, cast
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, field_serializer
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import SOMPI_PER_KAS, get_settings
from app.deps import get_http_client, get_redis
from app.kaspa_types import validate_kaspa_address
from app.payments import RpcUnavailableError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/feeds", tags=["internal"], include_in_schema=False)

FEED_AUTH_HEADER = "X-KasGate-Feed-Secret"
KAS_PRICE_CACHE_KEY = "kasgate:feed:kas-price:v1"
KAS_PRICE_CACHE_TTL_SECONDS = 30
KASPA_NETWORK_CACHE_KEY = "kasgate:feed:kaspa-network:v1"
KASPA_NETWORK_CACHE_TTL_SECONDS = 15
KASPA_ADDRESS_CACHE_KEY_PREFIX = "kasgate:feed:kaspa-address:v1:"
KASPA_ADDRESS_CACHE_TTL_SECONDS = 10
FEED_FETCH_TIMEOUT_SECONDS = 8.0
HASHRATE_WINDOW_SIZE = 1000
# The public REST API documents /info/hashrate as terahashes per second.
PUBLIC_HASHRATE_TH_TO_HS = Decimal("1000000000000")
COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
BINANCE_URL = "https://api.binance.com/api/v3/ticker/24hr"
PUBLIC_API_BY_NETWORK: dict[str, str] = {
    "kaspa:testnet-10": "https://api-tn10.kaspa.org",
    "kaspa:mainnet": "https://api.kaspa.org",
}

PositiveUsd = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Change24h = Annotated[float, Field(allow_inf_nan=False)]
NonNegativeInt = Annotated[int, Field(ge=0)]
NonNegativeFloat = Annotated[float, Field(ge=0, allow_inf_nan=False)]
KasAmount = Annotated[Decimal, Field(ge=0, max_digits=28, decimal_places=8, allow_inf_nan=False)]
KaspaAddressParam = Annotated[str, AfterValidator(validate_kaspa_address)]


class KasPriceFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: Literal["KAS"] = "KAS"
    usd: PositiveUsd
    usd_24h_change: Change24h | None
    source: Literal["coingecko", "binance"]
    fetched_at: datetime


class KaspaNetworkFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    network: str
    block_count: NonNegativeInt
    daa_score: NonNegativeInt
    hashrate_hs: NonNegativeFloat
    circulating_supply_kas: KasAmount
    difficulty: NonNegativeFloat
    fetched_at: datetime

    @field_serializer("circulating_supply_kas")
    def _supply(self, value: Decimal) -> str:
        return format(value, "f")


class KaspaAddressFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    address: str
    balance_kas: KasAmount
    utxo_count: NonNegativeInt
    fetched_at: datetime

    @field_serializer("balance_kas")
    def _balance(self, value: Decimal) -> str:
        return format(value, "f")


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


class _NodeDagReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    blockCount: NonNegativeInt
    virtualDaaScore: NonNegativeInt
    difficulty: NonNegativeFloat


class _NodeSupplyReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    circulatingSompi: NonNegativeInt


class _PublicDagReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    blockCount: NonNegativeInt
    virtualDaaScore: NonNegativeInt
    difficulty: NonNegativeFloat


class _PublicSupplyReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    circulatingSupply: NonNegativeInt


class _PublicHashrateReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hashrate: NonNegativeFloat


class _PublicBalanceReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    balance: NonNegativeInt


class _PublicUtxoCountReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: NonNegativeInt


class FeedNode(Protocol):
    """The subset of KaspaEngine used by the network and address feeds."""

    async def block_dag_info(self) -> dict[str, Any]: ...

    async def coin_supply(self) -> dict[str, Any]: ...

    async def estimate_network_hashes_per_second(self, window_size: int = HASHRATE_WINDOW_SIZE) -> int: ...

    async def balance_for_address(self, address: str) -> int: ...

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]: ...


def sompi_as_kas(sompi: int) -> Decimal:
    return Decimal(sompi) / Decimal(SOMPI_PER_KAS)


def public_api_base() -> str:
    network = get_settings().kaspa_network
    try:
        return PUBLIC_API_BY_NETWORK[network]
    except KeyError as exc:
        raise LookupError(f"no public Kaspa API is configured for {network}") from exc


def address_cache_key(address: str) -> str:
    return f"{KASPA_ADDRESS_CACHE_KEY_PREFIX}{address}"


def get_feed_node(request: Request) -> FeedNode:
    return cast(FeedNode, request.app.state.engine)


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


async def _network_from_node(node: FeedNode) -> KaspaNetworkFeed:
    dag = _NodeDagReply.model_validate(await node.block_dag_info())
    supply = _NodeSupplyReply.model_validate(await node.coin_supply())
    hashrate = await node.estimate_network_hashes_per_second(HASHRATE_WINDOW_SIZE)
    if hashrate < 0:
        raise ValueError("node hashrate is negative")
    return KaspaNetworkFeed(
        network=get_settings().kaspa_network,
        block_count=dag.blockCount,
        daa_score=dag.virtualDaaScore,
        hashrate_hs=float(hashrate),
        circulating_supply_kas=sompi_as_kas(supply.circulatingSompi),
        difficulty=dag.difficulty,
        fetched_at=datetime.now(UTC),
    )


async def _network_from_public_api(client: httpx.AsyncClient) -> KaspaNetworkFeed:
    base = public_api_base()
    dag_response, supply_response, hashrate_response = (
        await client.get(f"{base}/info/blockdag", timeout=FEED_FETCH_TIMEOUT_SECONDS),
        await client.get(f"{base}/info/coinsupply", timeout=FEED_FETCH_TIMEOUT_SECONDS),
        await client.get(f"{base}/info/hashrate", params={"stringOnly": "false"}, timeout=FEED_FETCH_TIMEOUT_SECONDS),
    )
    dag_response.raise_for_status()
    supply_response.raise_for_status()
    hashrate_response.raise_for_status()
    dag = _PublicDagReply.model_validate_json(dag_response.content)
    supply = _PublicSupplyReply.model_validate_json(supply_response.content)
    hashrate = _PublicHashrateReply.model_validate_json(hashrate_response.content)
    return KaspaNetworkFeed(
        network=get_settings().kaspa_network,
        block_count=dag.blockCount,
        daa_score=dag.virtualDaaScore,
        hashrate_hs=float(Decimal(str(hashrate.hashrate)) * PUBLIC_HASHRATE_TH_TO_HS),
        circulating_supply_kas=sompi_as_kas(supply.circulatingSupply),
        difficulty=dag.difficulty,
        fetched_at=datetime.now(UTC),
    )


async def fetch_kaspa_network(node: FeedNode, client: httpx.AsyncClient) -> KaspaNetworkFeed:
    """The Kaspa node first, the public REST API as the fallback. Raises LookupError when neither source answers."""
    try:
        return await _network_from_node(node)
    except (httpx.HTTPError, ValidationError, ValueError, RpcUnavailableError, AttributeError, TypeError):
        logger.warning("kaspa network source _network_from_node failed", exc_info=True)
    try:
        return await _network_from_public_api(client)
    except (httpx.HTTPError, ValidationError, ValueError, LookupError):
        logger.warning("kaspa network source _network_from_public_api failed", exc_info=True)
    raise LookupError("no Kaspa network source is available")


async def _address_from_node(node: FeedNode, address: str) -> KaspaAddressFeed:
    balance = await node.balance_for_address(address)
    if balance < 0:
        raise ValueError("node balance is negative")
    entries = await node.utxos_for_address(address)
    return KaspaAddressFeed(
        address=address,
        balance_kas=sompi_as_kas(balance),
        utxo_count=len(entries),
        fetched_at=datetime.now(UTC),
    )


async def _address_from_public_api(client: httpx.AsyncClient, address: str) -> KaspaAddressFeed:
    base = public_api_base()
    encoded = quote(address, safe="")
    balance_response, count_response = (
        await client.get(f"{base}/addresses/{encoded}/balance", timeout=FEED_FETCH_TIMEOUT_SECONDS),
        await client.get(f"{base}/addresses/{encoded}/utxos/count", timeout=FEED_FETCH_TIMEOUT_SECONDS),
    )
    balance_response.raise_for_status()
    count_response.raise_for_status()
    balance = _PublicBalanceReply.model_validate_json(balance_response.content)
    count = _PublicUtxoCountReply.model_validate_json(count_response.content)
    return KaspaAddressFeed(
        address=address,
        balance_kas=sompi_as_kas(balance.balance),
        utxo_count=count.count,
        fetched_at=datetime.now(UTC),
    )


async def fetch_kaspa_address(node: FeedNode, client: httpx.AsyncClient, address: str) -> KaspaAddressFeed:
    """The Kaspa node first, the public REST API as the fallback. Raises LookupError when neither source answers."""
    try:
        return await _address_from_node(node, address)
    except (httpx.HTTPError, ValidationError, ValueError, RpcUnavailableError, AttributeError, TypeError):
        logger.warning("kaspa address source _address_from_node failed", exc_info=True)
    try:
        return await _address_from_public_api(client, address)
    except (httpx.HTTPError, ValidationError, ValueError, LookupError):
        logger.warning("kaspa address source _address_from_public_api failed", exc_info=True)
    raise LookupError("no Kaspa address source is available")


def require_feed_secret(
    presented: Annotated[str | None, Header(alias=FEED_AUTH_HEADER)] = None,
) -> None:
    secret = get_settings().feed_secret
    if secret is None or presented is None:
        raise HTTPException(status_code=404, detail="Not Found")
    if not hmac.compare_digest(presented.encode("utf-8"), secret.get_secret_value().encode("utf-8")):
        raise HTTPException(status_code=404, detail="Not Found")


async def _cached_feed[T: BaseModel](
    redis: Redis,
    cache_key: str,
    ttl_seconds: int,
    model: type[T],
    load: Callable[[], Awaitable[T]],
    unavailable: str,
) -> T:
    try:
        cached = await redis.get(cache_key)
    except RedisError:
        logger.warning("%s cache read failed", cache_key, exc_info=True)
        cached = None
    if isinstance(cached, str | bytes) and cached:
        try:
            return model.model_validate_json(cached)
        except ValidationError:
            logger.warning("%s cache held an invalid entry", cache_key, exc_info=True)
    try:
        feed = await load()
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=unavailable) from exc
    try:
        await redis.set(cache_key, feed.model_dump_json(), ex=ttl_seconds)
    except RedisError:
        logger.warning("%s cache write failed", cache_key, exc_info=True)
    return feed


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


@router.get("/kaspa-network", response_model=KaspaNetworkFeed, dependencies=[Depends(require_feed_secret)])
async def kaspa_network(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    node: Annotated[FeedNode, Depends(get_feed_node)],
) -> KaspaNetworkFeed:
    return await _cached_feed(
        redis,
        KASPA_NETWORK_CACHE_KEY,
        KASPA_NETWORK_CACHE_TTL_SECONDS,
        KaspaNetworkFeed,
        lambda: fetch_kaspa_network(node, client),
        "network sources are unavailable",
    )


@router.get("/kaspa-address", response_model=KaspaAddressFeed, dependencies=[Depends(require_feed_secret)])
async def kaspa_address(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    node: Annotated[FeedNode, Depends(get_feed_node)],
    address: Annotated[KaspaAddressParam, Query()],
) -> KaspaAddressFeed:
    return await _cached_feed(
        redis,
        address_cache_key(address),
        KASPA_ADDRESS_CACHE_TTL_SECONDS,
        KaspaAddressFeed,
        lambda: fetch_kaspa_address(node, client, address),
        "address sources are unavailable",
    )
