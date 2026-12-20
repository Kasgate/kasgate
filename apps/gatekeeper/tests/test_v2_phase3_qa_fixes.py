"""Regression tests for the Phase 3 red-team findings: escrow locks enforce policy spend controls and agent identity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.audit_log import SQLiteAuditLog
from gatekeeper.circuit_breaker import KillSwitchRegistry
from gatekeeper.escrow import EscrowError, EscrowManager, SimulatedCovenantAdapter
from gatekeeper.policy import parse_policy
from gatekeeper.policy_engine import PolicyEngine
from gatekeeper.response_auditor import ResponseAuditPolicy, audit_response
from gatekeeper.session_keys import SessionKeyStore
from gatekeeper.v2_store import SQLiteDatabase, SQLiteEscrowStore, SQLiteSessionKeyStore, SQLiteSpendLedger

TOKEN = "t" * 40
ORIGIN = "https://api.example.com"
OTHER = "https://other.example.com"
AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}
PASSING = {"status_code": 200, "body_text": "ok", "latency_ms": 5}


class Env:
    def __init__(self, pol: dict[str, Any] | None = None, db_path: Path | None = None) -> None:
        self.db_path = db_path
        self.db = SQLiteDatabase(db_path) if db_path is not None else None
        db = self.db
        self.keys = SessionKeyStore(backend=SQLiteSessionKeyStore(db) if db is not None else None)
        self.switches = KillSwitchRegistry(db=db)
        self.engine = PolicyEngine(
            parse_policy({"schema_version": "gatekeeper.policy.v2", **(pol or {})}),
            ledger=SQLiteSpendLedger(db) if db is not None else None,
            session_keys=self.keys,
            audit_log=SQLiteAuditLog(db) if db is not None else None,
            kill_switches=self.switches,
        )
        self.manager = EscrowManager(
            policy_hash=self.engine.policy_hash,
            session_keys=self.keys,
            kill_switches=self.switches,
            backend=SQLiteEscrowStore(db) if db is not None else None,
            policy_engine=self.engine,
        )

    async def lock(self, **kw: Any) -> Any:
        args: dict[str, Any] = {
            "amount_sompi": 100,
            "buyer_address": "kaspatest:buyer",
            "merchant_address": "kaspatest:merchant",
            "timeout_seconds": 60,
            "origin": ORIGIN,
            "path": "/v1/data",
        }
        if "session_key_id" not in kw:
            args["agent_id"] = "agentT"
        args.update(kw)
        return await self.manager.lock(**args)

    def ledger_entry(self, reservation_id: str | None) -> Any:
        assert reservation_id is not None
        return self.engine.ledger.get(reservation_id)


async def denied(coro: Any, reason: str) -> None:
    with pytest.raises(EscrowError) as info:
        await coro
    assert info.value.code == reason


# --------------------------------------------------------------------------------------------------------------------
# HIGH: policy spend controls enforced on escrow locks
# --------------------------------------------------------------------------------------------------------------------


async def test_denylisted_origin_denied_on_lock() -> None:
    env = Env({"denylist": [{"origin": ORIGIN}]})
    await denied(env.lock(), "denylisted")
    assert (await env.lock(origin=OTHER)).state == "locked"


async def test_allowlist_only_denies_non_allowlisted_origin_on_lock() -> None:
    env = Env({"allowlist_only": True, "allowlist": [{"origin": OTHER}]})
    await denied(env.lock(), "not_allowlisted")
    assert (await env.lock(origin=OTHER)).state == "locked"


async def test_per_call_cap_enforced_on_lock() -> None:
    env = Env({"max_per_call_sompi": 50})
    await denied(env.lock(amount_sompi=51), "per_call_sompi_exceeded")
    assert (await env.lock(amount_sompi=50)).state == "locked"


async def test_session_key_budget_enforced_on_lock() -> None:
    env = Env()
    key = await env.keys.issue(
        policy_hash=env.engine.policy_hash, agent_id="agentA", ttl_seconds=600, max_cumulative_sompi=150
    )
    first = await env.lock(session_key_id=key.session_key_id, amount_sompi=100)
    assert first.agent_id == "agentA" and first.reservation_id
    await denied(env.lock(session_key_id=key.session_key_id, amount_sompi=100), "session_key_budget_exceeded")


async def test_frozen_agent_and_open_breaker_enforced_on_lock() -> None:
    env = Env()
    env.switches.freeze("agent", "agentT")
    await denied(env.lock(), "kill_switch_active")
    env.switches.unfreeze("agent", "agentT")
    env.switches.trip_origin_dispute(ORIGIN, "dsp_" + "0" * 32)
    await denied(env.lock(), "circuit_breaker_open")


async def test_lock_reserves_release_commits_and_refund_frees_capacity() -> None:
    env = Env({"max_daily_sompi": 150})
    first = await env.lock(amount_sompi=100)
    assert first.reservation_id is not None
    assert env.ledger_entry(first.reservation_id).status == "reserved"
    # reserved spend counts against the daily cap
    await denied(env.lock(amount_sompi=100), "daily_sompi_exceeded")

    released, result, _ = await env.manager.release_after_audit(first.escrow_id, PASSING)
    assert released.state == "released" and result.passed
    entry = env.ledger_entry(first.reservation_id)
    assert entry.status == "committed"
    receipt = env.engine.receipt_for_reservation(first.reservation_id)
    assert receipt is not None and receipt.txid == released.release_txid
    await denied(env.lock(amount_sompi=100), "daily_sompi_exceeded")  # committed spend still counts

    second = await env.lock(amount_sompi=50)
    await env.manager.release_after_audit(second.escrow_id, {"status_code": 500, "body_text": "x"})
    assert (await env.manager.get(second.escrow_id)).state == "disputed"
    assert env.ledger_entry(second.reservation_id).status == "reserved"  # disputed funds stay held
    refunded = await env.manager.refund_on_timeout(second.escrow_id)
    assert refunded.state == "refunded"
    assert env.ledger_entry(second.reservation_id).status == "released"


async def test_timeout_refund_frees_capacity() -> None:
    clock = {"now": 1_800_000_000.0}
    env = Env({"max_daily_sompi": 100})
    env.manager.clock = lambda: clock["now"]
    rec = await env.lock(amount_sompi=100, timeout_seconds=10)
    await denied(env.lock(amount_sompi=1), "daily_sompi_exceeded")
    clock["now"] += 11
    assert (await env.manager.refund_on_timeout(rec.escrow_id)).state == "refunded"
    assert env.ledger_entry(rec.reservation_id).status == "released"
    assert (await env.lock(amount_sompi=100)).state == "locked"


async def test_reservation_link_survives_sqlite_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "v2.sqlite"
    env = Env({"max_daily_sompi": 150}, db_path)
    rec = await env.lock(amount_sompi=100)
    assert env.db is not None
    env.db.close()

    fresh = Env({"max_daily_sompi": 150}, db_path)
    loaded = await fresh.manager.get(rec.escrow_id)
    assert loaded.reservation_id == rec.reservation_id
    await denied(fresh.lock(amount_sompi=100), "daily_sompi_exceeded")
    fresh.manager.clock = lambda: loaded.timeout_at + 1
    assert (await fresh.manager.refund_on_timeout(rec.escrow_id)).state == "refunded"
    assert fresh.ledger_entry(rec.reservation_id).status == "released"
    assert (await fresh.lock(amount_sompi=150)).state == "locked"


class FailingAdapter(SimulatedCovenantAdapter):
    def lock_funds(self, escrow_id: str, buyer_address: str, merchant_address: str, amount_sompi: int) -> str:
        raise RuntimeError("adapter down")


async def test_adapter_failure_releases_reservation() -> None:
    env = Env({"max_daily_sompi": 100})
    env.manager.adapter = FailingAdapter()
    with pytest.raises(RuntimeError):
        await env.lock(amount_sompi=100)
    env.manager.adapter = SimulatedCovenantAdapter()
    assert (await env.lock(amount_sompi=100)).state == "locked"


async def test_persist_failure_releases_reservation(tmp_path: Path) -> None:
    env = Env({"max_daily_sompi": 100}, tmp_path / "v2.sqlite")
    assert env.db is not None
    env.db.close()
    with pytest.raises(Exception):  # noqa: B017 - store outage fails closed
        await env.lock(amount_sompi=100)
    assert env.manager._escrows == {}  # noqa: SLF001


# --------------------------------------------------------------------------------------------------------------------
# MEDIUM: agent identity required
# --------------------------------------------------------------------------------------------------------------------


async def test_manager_requires_agent_identity() -> None:
    env = Env()
    await denied(env.lock(agent_id=None), "agent_identity_required")
    env.switches.freeze("agent", "agentT")
    await denied(env.lock(agent_id=None), "agent_identity_required")
    await denied(env.lock(), "kill_switch_active")


async def test_manager_without_policy_engine_fails_closed() -> None:
    env = Env()
    env.manager.policy_engine = None
    await denied(env.lock(), "policy_engine_unavailable")


def test_bare_nan_and_infinity_fail_require_json() -> None:
    policy = ResponseAuditPolicy(require_json=True)
    for body in ("NaN", "Infinity", "-Infinity", '{"a": NaN}'):
        result = audit_response(policy, {"status_code": 200, "body_text": body})
        assert not result.passed and "invalid_json" in result.failures, body
    assert audit_response(policy, {"status_code": 200, "body_text": '{"a": 1}'}).passed


# --------------------------------------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------------------------------------


def _app(tmp_path: Path, policy: dict[str, Any] | None = None, **kw: Any) -> Any:
    tmp_path.mkdir(parents=True, exist_ok=True)
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2", **(policy or {})}))
    settings = GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path,
        GATEKEEPER_ORIGIN_TOKEN=TOKEN,
        GATEKEEPER_CANARY_ENABLED=False,
        GATEKEEPER_POLICY_PATH=manifest,
        GATEKEEPER_V2_DB_PATH=tmp_path / "v2.sqlite",
        **kw,
    )
    return create_app(settings, auto_wire=False)


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


LOCK = {
    "amount_sompi": 100,
    "buyer_address": "kaspatest:buyer",
    "merchant_address": "kaspatest:merchant",
    "timeout_seconds": 60,
    "origin": ORIGIN,
    "path": "/v1/data",
    "agent_id": "agentT",
}


@pytest.mark.parametrize(
    ("policy", "body", "reason"),
    [
        ({"denylist": [{"origin": ORIGIN}]}, {}, "denylisted"),
        ({"allowlist_only": True, "allowlist": [{"origin": OTHER}]}, {}, "not_allowlisted"),
        ({"max_per_call_sompi": 50}, {"amount_sompi": 51}, "per_call_sompi_exceeded"),
    ],
)
async def test_http_policy_controls_deny_lock(
    tmp_path: Path, policy: dict[str, Any], body: dict[str, Any], reason: str
) -> None:
    async with _client(_app(tmp_path, policy)) as c:
        r = await c.post("/v2/escrow/lock", json={**LOCK, **body}, headers=AUTH)
        assert r.status_code == 403, r.text
        assert r.json()["error"] == reason
        assert (await c.get("/v2/escrow", headers=AUTH)).json()["count"] == 0


async def test_http_session_key_budget_denies_lock(tmp_path: Path) -> None:
    async with _client(_app(tmp_path)) as c:
        key = (
            await c.post(
                "/v2/session-keys",
                json={"agent_id": "agentA", "ttl_seconds": 600, "max_cumulative_sompi": 150},
                headers=AUTH,
            )
        ).json()
        body = {k: v for k, v in LOCK.items() if k != "agent_id"} | {"session_key_id": key["session_key_id"]}
        assert (await c.post("/v2/escrow/lock", json=body, headers=AUTH)).status_code == 201
        r = await c.post("/v2/escrow/lock", json=body, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "session_key_budget_exceeded"


async def test_http_lock_reservation_lifecycle_across_restart(tmp_path: Path) -> None:
    policy = {"max_daily_sompi": 150}
    async with _client(_app(tmp_path, policy)) as c:
        r = await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)
        assert r.status_code == 201, r.text
        first = r.json()
        assert first["reservation_id"]
        r = await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "daily_sompi_exceeded"
    async with _client(_app(tmp_path, policy)) as c:  # restart on the same SQLite DB
        got = (await c.get(f"/v2/escrow/{first['escrow_id']}", headers=AUTH)).json()
        assert got["reservation_id"] == first["reservation_id"]
        r = await c.post(f"/v2/escrow/{first['escrow_id']}/audit-and-release", json=PASSING, headers=AUTH)
        assert r.status_code == 200 and r.json()["escrow"]["state"] == "released"
        receipts = (await c.get("/v2/audit/receipts", headers=AUTH)).json()["receipts"]
        bound = [x for x in receipts if x.get("reservation_id") == first["reservation_id"]]
        assert bound and bound[0]["txid"] == r.json()["escrow"]["release_txid"]
        r = await c.post("/v2/escrow/lock", json={**LOCK, "amount_sompi": 50}, headers=AUTH)
        assert r.status_code == 201, r.text
        second = r.json()
        await c.post(f"/v2/escrow/{second['escrow_id']}/audit-and-release", json={"status_code": 500}, headers=AUTH)
        r = await c.post(f"/v2/escrow/{second['escrow_id']}/refund", headers=AUTH)
        assert r.status_code == 200 and r.json()["state"] == "refunded"
    async with _client(_app(tmp_path, policy)) as c:
        # released-by-refund capacity is restored: 100 committed + 50 new fits the 150 daily cap
        r = await c.post("/v2/escrow/lock", json={**LOCK, "amount_sompi": 50, "origin": OTHER}, headers=AUTH)
        assert r.status_code == 201, r.text


@pytest.mark.parametrize("extra", [{}, {"agent_id": ""}, {"session_key_id": "", "agent_id": ""}])
async def test_http_lock_requires_agent_identity(tmp_path: Path, extra: dict[str, Any]) -> None:
    async with _client(_app(tmp_path)) as c:
        await c.post("/v2/kill-switch/freeze", json={"scope": "agent", "target_id": "agentT"}, headers=AUTH)
        body = {k: v for k, v in LOCK.items() if k != "agent_id"} | extra
        r = await c.post("/v2/escrow/lock", json=body, headers=AUTH)
        assert r.status_code == 422, r.text
        r = await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "kill_switch_active"


async def test_http_short_dispute_secret_fails_closed(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, GATEKEEPER_DISPUTE_SIGNING_SECRET="short")) as c:
        r = await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)
        assert r.status_code == 503
        r = await c.post("/v2/policy/evaluate", json={"amount_sompi": 1, "origin": ORIGIN}, headers=AUTH)
        assert r.json()["allowed"] is False
    async with _client(_app(tmp_path / "ok", GATEKEEPER_DISPUTE_SIGNING_SECRET="s" * 32)) as c:
        assert (await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)).status_code == 201
