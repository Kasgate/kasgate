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


@pytest.mark.parametrize(
    "changes",
    [
        {"rpc_failover_count": "bad"},
        {"rpc_failover_count": float("inf")},
        {"rpc_failover_count": float("nan")},
        {"rpc_same_node_reconnect_count": "bad"},
        {"rpc_same_node_reconnect_count": float("-inf")},
        {"rpc_same_node_reconnect_count": [1]},
        {"pid": None},
        {"pid": "bad"},
        {"updated_ts": "bad"},
        {"updated_ts": float("inf")},
        {"worker_id": None},
        {"updated_at": None},
        {"rpc_last_failover_at": 5},
        {"kaspa_rpc": "bad"},
        {"node_synced": []},
    ],
)
async def test_healthz_skips_malformed_worker_entries(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    bad = json.loads(_other_worker("bad-worker", 3, 4))
    bad.update(changes)
    await redis.hset(worker_state_key(NETWORK), "bad-worker", json.dumps(bad))
    missing = json.loads(_other_worker("missing-pid", 3, 4))
    del missing["pid"]
    await redis.hset(worker_state_key(NETWORK), "missing-pid", json.dumps(missing))
    await redis.hset(worker_state_key(NETWORK), "garbage", "not json")
    await redis.hset(worker_state_key(NETWORK), "good-worker", _other_worker("good-worker", 2, 1))
    body = await _get_health(redis, _engine(), monkeypatch)
    assert {w["worker_id"] for w in body["rpc_workers"]} == {"local", "good-worker"}
    assert body["rpc_failover_count_total"] == 2
    assert body["rpc_same_node_reconnect_count_total"] == 1


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("primary", "primary"),
        ("fallback1", "fallback1"),
        ("fallback4", "fallback4"),
        (None, None),
        ("wss://poisoned.example.net/kaspa/wrpc/borsh", "unknown"),
        ("poisoned.example.net", "unknown"),
        ("fallback5", "unknown"),
        ({"host": "poisoned.example.net"}, "unknown"),
    ],
)
async def test_healthz_only_returns_known_worker_role_labels(
    monkeypatch: pytest.MonkeyPatch, stored: Any, expected: str | None
) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    item = json.loads(_other_worker("other-worker", 0, 0))
    item["rpc_active_url"] = stored
    item["unexpected"] = "wss://poisoned.example.net/"
    await redis.hset(worker_state_key(NETWORK), "other-worker", json.dumps(item))
    body = await _get_health(redis, _engine(), monkeypatch)
    other = next(w for w in body["rpc_workers"] if w["worker_id"] == "other-worker")
    assert other["rpc_active_url"] == expected
    assert "poisoned.example.net" not in json.dumps(body)


@pytest.mark.parametrize(("others", "reported", "complete"), [(63, 64, True), (70, 64, False)])
async def test_healthz_caps_reported_workers(
    monkeypatch: pytest.MonkeyPatch, others: int, reported: int, complete: bool
) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    for index in range(others):
        name = f"worker-{index}"
        await redis.hset(worker_state_key(NETWORK), name, _other_worker(name, 1, 0))
    body = await _get_health(redis, _engine(), monkeypatch)
    assert len(body["rpc_workers"]) == reported
    assert body["rpc_workers_complete"] is complete
    assert any(w["worker_id"] == "local" for w in body["rpc_workers"])
    assert body["rpc_failover_count_total"] == reported - 1


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("worker-normal", "worker-normal"),
        ("bad\ud800id", "bad\ufffdid"),
        ("bad\udfffid\u0000", "bad\ufffdid\ufffd"),
        ("bad\u200bid\u2028", "bad\ufffdid\ufffd"),
        ("x" * 200, "x" * 64),
        ("\ud800" * 100, "\ufffd" * 64),
    ],
)
async def test_healthz_worker_id_is_safe_to_serialize(
    monkeypatch: pytest.MonkeyPatch, stored: str, expected: str
) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.hset(worker_state_key(NETWORK), "stored-worker", _other_worker(stored, 1, 0))
    body = await _get_health(redis, _engine(), monkeypatch)
    ids = {w["worker_id"] for w in body["rpc_workers"]}
    assert ids == {"local", expected}
    for value in ids:
        assert len(value) <= 64
        value.encode("utf-8", errors="strict")
    json.dumps(body, ensure_ascii=False).encode("utf-8", errors="strict")
    assert body["rpc_workers_complete"] is True
