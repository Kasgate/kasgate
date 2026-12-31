"""Per-worker Kaspa RPC state shared through Redis, so /healthz can report every gateway worker.

Each uvicorn worker owns its own KaspaEngine and its own node connection, and /healthz used to report only the
worker that happened to answer. Every worker now publishes its RPC state to a Redis hash once per health poll
interval; entries older than WORKER_STATE_TTL_SECONDS are ignored. Only role labels (primary, fallback1, ...) are
stored, never a URL. Publishing and reading are best effort: a Redis problem never breaks /healthz, which then
reports the local worker only and marks the worker list incomplete.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Final, cast

from redis.asyncio import Redis

from app.kaspa_engine import HEALTH_POLL_SECONDS, KaspaEngine

logger = logging.getLogger("kasgate.kaspa_worker_health")

WORKER_STATE_KEY_PREFIX: Final = "kasgate:rpc_workers:v1:"
WORKER_STATE_TTL_SECONDS: Final = 30
WORKER_READ_TIMEOUT_SECONDS: Final = 0.2
PUBLISH_INTERVAL_SECONDS: Final = HEALTH_POLL_SECONDS


def worker_state_key(network: str) -> str:
    return f"{WORKER_STATE_KEY_PREFIX}{network}"


def local_worker_state(engine: KaspaEngine, worker_id: str, *, now: float | None = None) -> dict[str, Any]:
    """This worker's RPC state (role labels only)."""
    rpc = engine.rpc_status()
    return {
        "worker_id": worker_id,
        "pid": os.getpid(),
        "rpc_active_url": rpc["rpc_active_url"],
        "rpc_using_fallback": rpc["rpc_using_fallback"],
        "rpc_failover_count": rpc["rpc_failover_count"],
        "rpc_last_failover_at": rpc["rpc_last_failover_at"],
        "rpc_same_node_reconnect_count": engine.rpc_same_node_reconnect_count,
        "kaspa_rpc": engine.is_connected(),
        "node_synced": engine.node_synced,
        "updated_at": datetime.fromtimestamp(time.time() if now is None else now, UTC).isoformat(),
        "updated_ts": time.time() if now is None else now,
    }


def _public(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k != "updated_ts"}


class WorkerHealthPublisher:
    """Background task: publish this worker's RPC state every PUBLISH_INTERVAL_SECONDS."""

    def __init__(self, redis: Redis, engine: KaspaEngine, network: str) -> None:
        self._redis = redis
        self._engine = engine
        self._key = worker_state_key(network)
        self.worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._task: asyncio.Task[None] | None = None

    async def publish_once(self) -> None:
        state = local_worker_state(self._engine, self.worker_id)
        try:
            async with asyncio.timeout(WORKER_READ_TIMEOUT_SECONDS * 5):
                await cast(Any, self._redis).hset(self._key, self.worker_id, json.dumps(state))
                await self._redis.expire(self._key, WORKER_STATE_TTL_SECONDS * 4)
        except Exception as exc:  # noqa: BLE001 - telemetry only, never affects the gateway
            logger.debug("worker RPC state publish failed: %s", type(exc).__name__)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="kasgate-rpc-worker-health")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        try:
            async with asyncio.timeout(WORKER_READ_TIMEOUT_SECONDS * 5):
                await cast(Any, self._redis).hdel(self._key, self.worker_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("worker RPC state cleanup failed: %s", type(exc).__name__)

    async def _run(self) -> None:
        while True:
            try:
                await self.publish_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - telemetry only, never affects shutdown
                logger.debug("worker RPC state publish failed: %s", type(exc).__name__)
            await asyncio.sleep(PUBLISH_INTERVAL_SECONDS)


async def collect_worker_states(
    redis: Redis | None,
    engine: KaspaEngine,
    network: str,
    worker_id: str,
) -> dict[str, Any]:
    """All fresh worker states plus aggregates; falls back to the local worker marked incomplete."""
    local = local_worker_state(engine, worker_id)
    states: list[dict[str, Any]] = []
    complete = False
    if redis is not None:
        try:
            async with asyncio.timeout(WORKER_READ_TIMEOUT_SECONDS):
                raw = await cast(Any, redis).hgetall(worker_state_key(network))
            cutoff = time.time() - WORKER_STATE_TTL_SECONDS
            for value in (raw or {}).values():
                try:
                    item = json.loads(value)
                except (TypeError, ValueError):
                    continue
                if isinstance(item, dict) and float(item.get("updated_ts", 0)) >= cutoff:
                    states.append(item)
            if not any(item.get("worker_id") == worker_id for item in states):
                states.append(local)
            complete = True
        except Exception as exc:  # noqa: BLE001 - includes TimeoutError
            logger.warning("worker RPC state read failed, reporting local worker only: %s", type(exc).__name__)
            states = []
    if not complete:
        states = [local]
    states.sort(key=lambda item: str(item.get("worker_id")))
    return {
        "rpc_workers": [_public(item) for item in states],
        "rpc_workers_complete": complete,
        "rpc_failover_count_total": sum(int(item.get("rpc_failover_count") or 0) for item in states),
        "rpc_same_node_reconnect_count": int(local["rpc_same_node_reconnect_count"]),
        "rpc_same_node_reconnect_count_total": sum(
            int(item.get("rpc_same_node_reconnect_count") or 0) for item in states
        ),
    }
