"""kasrelay-v1 node health: the 60-second probe of listed `kaspa-node` endpoints and its Redis-backed read helpers."""

import asyncio
import json
import logging
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Final

import httpx
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models import Endpoint, Merchant
from app.schemas import NodeHealth
from app.security import allow_own_ip, decrypt_headers, is_upstream_admin

logger = logging.getLogger("kasgate.node_health")

NODE_ROLE: Final = "kaspa-node"
ORIGIN_SECRET_HEADER: Final = "X-KasGate-Origin-Secret"  # noqa: S105 - a header name, not a secret
PROBE_PATH: Final = "/v1/info"
PROBE_TIMEOUT_SECONDS: Final = 5.0
MAX_CONCURRENT_PROBES: Final = 10
MAX_BACKOFF_SECONDS: Final = 600.0
MAX_BODY_BYTES: Final = 65_536
SAMPLE_WINDOW_SECONDS: Final = 86_400
STATE_KEY_PREFIX: Final = "kasgate:node_health:v1:"
SAMPLES_KEY_PREFIX: Final = "kasgate:node_health:samples:v1:"


class _State(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_synced: bool | None = None
    latency_ms: int | None = Field(default=None, ge=0)
    last_checked_at: float
    virtual_daa_score: int | None = None
    failures: int = Field(default=0, ge=0)
    next_due_at: float


def backoff_seconds(failures: int, interval: float) -> float:
    """Delay before the next probe: the interval after a success, then 60 s, 2 min, 4 min ... capped at 10 min."""
    if failures <= 0:
        return interval
    return float(min(MAX_BACKOFF_SECONDS, interval * (2 ** (failures - 1))))


def _state_key(slug: str) -> str:
    return f"{STATE_KEY_PREFIX}{slug}"


def _samples_key(slug: str) -> str:
    return f"{SAMPLES_KEY_PREFIX}{slug}"


def node_health_for(roles: Iterable[str], slug: str, health: dict[str, NodeHealth]) -> NodeHealth | None:
    """Shared builder: `node_health` for kaspa-node endpoints (all-null before the first check), None otherwise."""
    if NODE_ROLE not in roles:
        return None
    return health.get(slug, NodeHealth())


async def load_node_health(redis: Redis, slugs: Sequence[str]) -> dict[str, NodeHealth]:
    result: dict[str, NodeHealth] = {}
    for slug in slugs:
        try:
            raw = await redis.get(_state_key(slug))
            if not raw:
                continue
            state = _State.model_validate(json.loads(raw))
            samples = await redis.zrangebyscore(
                _samples_key(slug), state.last_checked_at - SAMPLE_WINDOW_SECONDS, "+inf"
            )
        except (RedisError, ValueError):
            logger.warning("node health read failed for %s", slug)
            continue
        ok = sum(1 for member in samples if str(member).endswith(":1"))
        result[slug] = NodeHealth(
            is_synced=state.is_synced,
            latency_ms=state.latency_ms,
            uptime_24h=(ok / len(samples)) if samples else None,
            last_checked_at=datetime.fromtimestamp(state.last_checked_at, UTC),
        )
    return result


def _origin_headers(token: bytes | None) -> dict[str, str]:
    for name, value in decrypt_headers(token).items():
        if name.lower() == ORIGIN_SECRET_HEADER.lower():
            return {ORIGIN_SECRET_HEADER: value}
    return {}


async def _fetch_info(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> dict[str, object]:
    async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
        request = client.build_request("GET", url, headers=headers)
        response = await client.send(request, stream=True, follow_redirects=False)
        try:
            if not 200 <= response.status_code < 300:
                raise ValueError(f"status {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    raise ValueError("oversized body")
        finally:
            await response.aclose()
    data = json.loads(bytes(body))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


async def probe_endpoint(
    client: httpx.AsyncClient, redis: Redis, endpoint: Endpoint, *, interval: float, now: float | None = None
) -> bool:
    """Probe one endpoint's origin directly and store the result; returns True on success. Never logs the secret."""
    moment = time.time() if now is None else now
    previous_failures = 0
    try:
        raw = await redis.get(_state_key(endpoint.slug))
        if raw:
            previous_failures = _State.model_validate(json.loads(raw)).failures
    except (RedisError, ValueError):
        previous_failures = 0
    info: dict[str, object] | None = None
    latency_ms = 0
    started = time.monotonic()
    try:
        headers = _origin_headers(endpoint.upstream_headers_encrypted)
        url = f"{endpoint.upstream_url.rstrip('/')}{PROBE_PATH}"
        # N6: the guarded client refuses the gateway's own public IP at connect time unless the endpoint's merchant is
        # admin-flagged (UPSTREAM_ADMIN_MERCHANT_IDS), exactly as the paid proxy does. Without this an admin-flagged
        # kaspa-node served from the gateway itself (e.g. http://<own ip>/_kasrelay) could never report is_synced.
        with allow_own_ip(is_upstream_admin(endpoint.merchant_id, get_settings())):
            info = await _fetch_info(client, url, headers)
        latency_ms = max(0, round((time.monotonic() - started) * 1000))
    except Exception as exc:
        logger.info("node health probe failed for %s: %s", endpoint.slug, type(exc).__name__)
    ok = info is not None
    failures = 0 if ok else previous_failures + 1
    synced = info.get("isSynced") if info is not None else None
    daa = info.get("virtualDaaScore") if info is not None else None
    state = _State(
        is_synced=synced if isinstance(synced, bool) else None,
        latency_ms=latency_ms if ok else None,
        last_checked_at=moment,
        virtual_daa_score=daa if isinstance(daa, int) and not isinstance(daa, bool) else None,
        failures=failures,
        next_due_at=moment + backoff_seconds(failures, interval),
    )
    try:
        key = _samples_key(endpoint.slug)
        async with redis.pipeline(transaction=False) as pipe:
            pipe.set(_state_key(endpoint.slug), state.model_dump_json(), ex=SAMPLE_WINDOW_SECONDS * 2)
            pipe.zadd(key, {f"{moment}:{int(ok)}": moment})
            pipe.zremrangebyscore(key, "-inf", moment - SAMPLE_WINDOW_SECONDS)
            pipe.expire(key, SAMPLE_WINDOW_SECONDS * 2)
            await pipe.execute()
    except RedisError:
        logger.warning("node health write failed for %s", endpoint.slug)
    return ok


async def run_node_health_pass(
    maker: async_sessionmaker[AsyncSession],
    redis: Redis,
    client: httpx.AsyncClient,
    *,
    interval: float,
    now: float | None = None,
) -> int:
    """One pass: probe every due, active, publicly listed kaspa-node endpoint (max 10 at once); returns probes run."""
    moment = time.time() if now is None else now
    async with maker() as session:
        endpoints = await _listed_node_endpoints(session)
    due: list[Endpoint] = []
    for endpoint in endpoints:
        try:
            raw = await redis.get(_state_key(endpoint.slug))
            next_due = _State.model_validate(json.loads(raw)).next_due_at if raw else 0.0
        except (RedisError, ValueError):
            next_due = 0.0
        if next_due <= moment:
            due.append(endpoint)
    gate = asyncio.Semaphore(MAX_CONCURRENT_PROBES)

    async def _one(endpoint: Endpoint) -> None:
        async with gate:
            await probe_endpoint(client, redis, endpoint, interval=interval, now=moment)

    await asyncio.gather(*(_one(endpoint) for endpoint in due))
    return len(due)


async def _listed_node_endpoints(session: AsyncSession) -> list[Endpoint]:
    rows = await session.execute(
        select(Endpoint)
        .join(Merchant, Merchant.id == Endpoint.merchant_id)
        .where(
            Endpoint.is_active.is_(True),
            Endpoint.is_public_listed.is_(True),
            Merchant.is_active.is_(True),
            Endpoint.agent_roles.contains([NODE_ROLE]),
        )
    )
    endpoints = list(rows.scalars())
    session.expunge_all()
    return endpoints


class NodeHealthJob:
    """Background task started by the app lifespan; one pass every `node_health_interval_seconds`."""

    def __init__(self, maker: async_sessionmaker[AsyncSession], redis: Redis, client: httpx.AsyncClient) -> None:
        self._maker = maker
        self._redis = redis
        self._client = client
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="kasgate-node-health")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.info("node health job stopped")
            self._task = None

    async def _run(self) -> None:
        while True:
            interval = get_settings().node_health_interval_seconds
            try:
                await run_node_health_pass(self._maker, self._redis, self._client, interval=interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("node health pass failed")
            await asyncio.sleep(interval)
