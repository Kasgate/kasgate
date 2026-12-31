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
import math
import os
import time
import unicodedata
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
MAX_REPORTED_WORKERS: Final = 64
MAX_WORKER_ID_LENGTH: Final = 64
KNOWN_RPC_ROLES: Final = frozenset({"primary", "fallback1", "fallback2", "fallback3", "fallback4"})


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


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _safe_worker_id(value: str) -> str:
    """A bounded worker identifier that is always safe to encode as UTF-8 and serialize into JSON."""
    cleaned = []
    for char in value[:MAX_WORKER_ID_LENGTH]:
        category = unicodedata.category(char)
        if category.startswith("C") or category in {"Zl", "Zp"}:
            cleaned.append("\ufffd")
        else:
            cleaned.append(char)
    return "".join(cleaned)


def _sanitized_worker(item: Any, cutoff: float) -> dict[str, Any] | None:
    """A validated, fresh worker entry, or None. Only known fields and known role labels are returned."""
    try:
        if not isinstance(item, dict):
            return None
        updated = item.get("updated_ts")
        if not _finite_number(updated) or cast(float, updated) < cutoff:
            return None
        worker_id = item.get("worker_id")
        pid = item.get("pid")
        updated_at = item.get("updated_at")
        if not isinstance(worker_id, str) or not worker_id or not isinstance(updated_at, str):
            return None
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 0:
            return None
        worker_id = _safe_worker_id(worker_id)
        out: dict[str, Any] = {"worker_id": worker_id, "pid": pid}
        for name in ("rpc_failover_count", "rpc_same_node_reconnect_count"):
            count = item.get(name, 0)
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                return None
            out[name] = count
        for name, default in (("rpc_using_fallback", False), ("kaspa_rpc", False)):
            flag = item.get(name, default)
            if not isinstance(flag, bool):
                return None
            out[name] = flag
        synced = item.get("node_synced")
        if synced is not None and not isinstance(synced, bool):
            return None
        last = item.get("rpc_last_failover_at")
        if last is not None:
            if not isinstance(last, str):
                return None
            datetime.fromisoformat(last)
        datetime.fromisoformat(updated_at)
        role = item.get("rpc_active_url")
        if role is not None and not (isinstance(role, str) and role in KNOWN_RPC_ROLES):
            role = "unknown"
        out.update(
            rpc_active_url=role,
            rpc_last_failover_at=last,
            node_synced=synced,
            updated_at=updated_at,
            updated_ts=updated,
        )
        return out
    except Exception:  # noqa: BLE001 - one bad entry must not break the public health endpoint
        return None


async def collect_worker_states(
    redis: Redis | None,
    engine: KaspaEngine,
    network: str,
    worker_id: str,
) -> dict[str, Any]:
    """All fresh worker states plus aggregates; falls back to the local worker marked incomplete."""
    worker_id = _safe_worker_id(worker_id)
    local = local_worker_state(engine, worker_id)
    states: list[dict[str, Any]] = []
    complete = False
    if redis is not None:
        try:
            async with asyncio.timeout(WORKER_READ_TIMEOUT_SECONDS):
                raw = await cast(Any, redis).hgetall(worker_state_key(network))
            cutoff = time.time() - WORKER_STATE_TTL_SECONDS
            seen: set[str] = set()
            for value in (raw or {}).values():
                try:
                    decoded = json.loads(value)
                except Exception:  # noqa: BLE001 - malformed, oversized or deeply nested entry
                    decoded = None
                item = _sanitized_worker(decoded, cutoff)
                if item is not None and item["worker_id"] not in seen:
                    seen.add(item["worker_id"])
                    states.append(item)
            local_entry = _sanitized_worker(local, float("-inf"))
            states = [item for item in states if item["worker_id"] != worker_id]
            if local_entry is not None:
                states.insert(0, local_entry)
            complete = True
        except Exception as exc:  # noqa: BLE001 - includes TimeoutError
            logger.warning("worker RPC state read failed, reporting local worker only: %s", type(exc).__name__)
            states = []
            complete = False
    if not complete:
        local_entry = _sanitized_worker(local, float("-inf"))
        states = [local_entry] if local_entry is not None else []
    if len(states) > MAX_REPORTED_WORKERS:
        # Keep the answering worker even when the list is truncated.
        states = [item for item in states if item["worker_id"] == worker_id] + [
            item for item in states if item["worker_id"] != worker_id
        ]
        states = states[:MAX_REPORTED_WORKERS]
        complete = False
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
