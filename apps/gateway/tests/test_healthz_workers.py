"""/healthz reports the Kaspa RPC state of every gateway worker (shared through Redis)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import fakeredis.aioredis
import httpx
import pytest

from app import main as main_module
from app.kaspa_engine import KaspaEngine
from app.kaspa_worker_health import (
    WORKER_STATE_TTL_SECONDS,
    WorkerHealthPublisher,
    collect_worker_states,
    worker_state_key,
)

NETWORK = "kaspa:testnet-10"


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, _statement: object) -> None:
        return None


def _engine() -> KaspaEngine:
    from app.config import get_settings

    return KaspaEngine(get_settings())


async def _get_health(
    redis: Any, engine: KaspaEngine, monkeypatch: pytest.MonkeyPatch, publisher: Any = None
) -> dict[str, Any]:
    from app.deps import get_sessionmaker

    monkeypatch.setattr(main_module, "kaspa_engine", engine)
    application = main_module.create_app()
    application.dependency_overrides[get_sessionmaker] = lambda: _Session
    application.state.redis = redis
    if publisher is not None:
        application.state.rpc_worker_health = publisher
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://gw.test") as c:
        response = await c.get("/healthz")
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def _other_worker(worker_id: str, failovers: int, reconnects: int, age: float = 0.0) -> str:
    return json.dumps(
        {
            "worker_id": worker_id,
            "pid": 4242,
            "rpc_active_url": "fallback1",
            "rpc_using_fallback": True,
            "rpc_failover_count": failovers,
            "rpc_last_failover_at": None,
            "rpc_same_node_reconnect_count": reconnects,
            "kaspa_rpc": True,
            "node_synced": True,
            "updated_at": "2026-12-31T00:00:00+00:00",
            "updated_ts": time.time() - age,
        }
    )


async def test_healthz_lists_both_workers_and_aggregates(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    engine = _engine()
    engine.rpc_failover_count = 2
    engine.rpc_same_node_reconnect_count = 1
    await redis.hset(worker_state_key(NETWORK), "other-worker", _other_worker("other-worker", 3, 4))
    body = await _get_health(redis, engine, monkeypatch)
    assert body["rpc_workers_complete"] is True
    assert len(body["rpc_workers"]) == 2
    assert {w["worker_id"] for w in body["rpc_workers"]} >= {"other-worker"}
    assert body["rpc_failover_count"] == 2  # existing field stays the answering worker's own count
    assert body["rpc_failover_count_total"] == 5
    assert body["rpc_same_node_reconnect_count"] == 1
    assert body["rpc_same_node_reconnect_count_total"] == 5
    other = next(w for w in body["rpc_workers"] if w["worker_id"] == "other-worker")
    assert other["rpc_active_url"] == "fallback1" and other["rpc_using_fallback"] is True
    assert "updated_ts" not in other


async def test_healthz_ignores_stale_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.hset(
        worker_state_key(NETWORK), "dead-worker", _other_worker("dead-worker", 9, 9, age=WORKER_STATE_TTL_SECONDS + 5)
    )
    body = await _get_health(redis, _engine(), monkeypatch)
    assert [w["worker_id"] for w in body["rpc_workers"]] != ["dead-worker"]
    assert all(w["worker_id"] != "dead-worker" for w in body["rpc_workers"])
    assert body["rpc_failover_count_total"] == 0


async def test_healthz_redis_failure_reports_local_worker_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        async def ping(self) -> bool:
            return True

        async def hgetall(self, _key: str) -> dict[str, str]:
            raise ConnectionError("redis down")

    body = await _get_health(Broken(), _engine(), monkeypatch)
    assert body["rpc_workers_complete"] is False
    assert len(body["rpc_workers"]) == 1
    assert body["status"] in {"ok", "degraded"}


async def test_healthz_slow_redis_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    class Slow:
        async def ping(self) -> bool:
            return True

        async def hgetall(self, _key: str) -> dict[str, str]:
            await asyncio.sleep(2)
            return {}

    started = time.monotonic()
    body = await _get_health(Slow(), _engine(), monkeypatch)
    assert time.monotonic() - started < 1.0
    assert body["rpc_workers_complete"] is False
    assert len(body["rpc_workers"]) == 1


async def test_healthz_workers_never_expose_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    engine = _engine()
    publisher = WorkerHealthPublisher(redis, engine, NETWORK)
    await publisher.publish_once()
    await redis.hset(worker_state_key(NETWORK), "other-worker", _other_worker("other-worker", 1, 0))
    body = await _get_health(redis, engine, monkeypatch, publisher)
    text = json.dumps(body)
    assert "ws://" not in text and "wss://" not in text and "wrpc" not in text
    assert len(body["rpc_workers"]) == 2


async def test_publisher_roundtrip_and_cleanup() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    publisher = WorkerHealthPublisher(redis, _engine(), NETWORK)
    await publisher.publish_once()
    stored = await redis.hgetall(worker_state_key(NETWORK))
    assert publisher.worker_id in stored
    result = await collect_worker_states(redis, publisher._engine, NETWORK, publisher.worker_id)
    assert result["rpc_workers_complete"] is True and len(result["rpc_workers"]) == 1
    await publisher.stop()
    assert publisher.worker_id not in await redis.hgetall(worker_state_key(NETWORK))
