"""GateKeeper v2 Phase 2 (GK-2.2) Section 5 CI verification gates."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from gatekeeper.alerts import (
    AlertDispatcher,
    AlertEvent,
    AlertTarget,
    WebhookUrlRejected,
    format_for_target,
    validate_webhook_url,
    verify_signature,
)
from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.audit_log import InMemoryAuditLog, SQLiteAuditLog, compute_receipt_hash
from gatekeeper.circuit_breaker import BreakerConfig, KillSwitchRegistry
from gatekeeper.policy import parse_policy
from gatekeeper.policy_engine import EvaluationRequest, PolicyEngine
from gatekeeper.session_keys import SessionKeyStore
from gatekeeper.v2_store import (
    SQLiteDatabase,
    SQLiteSessionKeyStore,
    SQLiteSpendLedger,
    StoreError,
)

TOKEN = "t" * 40
NOW = 1_800_000_000.0
ORIGIN = "https://api.example.com"
AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}
PUBLIC = lambda host: ["8.8.8.8"]  # noqa: E731 - deterministic public DNS answer for tests


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def policy(**overrides: Any) -> Any:
    data: dict[str, Any] = {"schema_version": "gatekeeper.policy.v2"}
    data.update(overrides)
    return parse_policy(data)


def req(amount: int = 100, **kw: Any) -> EvaluationRequest:
    kw.setdefault("origin", ORIGIN)
    kw.setdefault("path", "/v1/data")
    return EvaluationRequest(amount_sompi=amount, **kw)


def sqlite_engine(path: Path, pol: Any = None, **kw: Any) -> tuple[PolicyEngine, SQLiteDatabase]:
    db = SQLiteDatabase(path)
    engine = PolicyEngine(
        pol or policy(max_daily_sompi=1000),
        ledger=SQLiteSpendLedger(db),
        session_keys=SessionKeyStore(backend=SQLiteSessionKeyStore(db)),
        audit_log=SQLiteAuditLog(db),
        kill_switches=KillSwitchRegistry(db=db),
        **kw,
    )
    return engine, db


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _settings(tmp_path: Path, **kw: Any) -> GateKeeperApiSettings:
    return GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path, GATEKEEPER_ORIGIN_TOKEN=TOKEN, GATEKEEPER_CANARY_ENABLED=False, **kw
    )


# --------------------------------------------------------------------------------------------------------------------
# SQLite restart durability
# --------------------------------------------------------------------------------------------------------------------


async def test_sqlite_spend_caps_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "v2.sqlite"
    engine, db = sqlite_engine(path, policy(max_daily_sompi=1000, max_hourly_sompi=600))
    first = await engine.evaluate(req(400), reserve=True)
    assert first.allowed and first.reservation_id
    await engine.commit(first.reservation_id)
    second = await engine.evaluate(req(150), reserve=True)  # stays reserved across restart
    assert second.allowed
    db.close()

    engine2, db2 = sqlite_engine(path, policy(max_daily_sompi=1000, max_hourly_sompi=600))
    assert (await engine2.evaluate(req(51), reserve=True)).reason == "hourly_sompi_exceeded"
    assert (await engine2.evaluate(req(50), reserve=True)).allowed
    engine2.clock = lambda: time.time() + 7200  # hourly window rolls over; daily window still holds
    assert (await engine2.evaluate(req(401), reserve=True)).reason == "daily_sompi_exceeded"
    mode = db2.execute("PRAGMA journal_mode")[0][0]
    assert str(mode).lower() == "wal"


async def test_sqlite_session_keys_survive_restart_including_spent_and_revoked(tmp_path: Path) -> None:
    path = tmp_path / "v2.sqlite"
    engine, db = sqlite_engine(path, policy())
    key = await engine.session_keys.issue(
        policy_hash=engine.policy_hash, agent_id="a1", ttl_seconds=3600, max_cumulative_sompi=500
    )
    kid = key.session_key_id
    spent = await engine.evaluate(req(200, session_key_id=kid), reserve=True)
    assert spent.reservation_id
    await engine.commit(spent.reservation_id)
    held = await engine.evaluate(req(100, session_key_id=kid), reserve=True)  # open reservation survives restart
    assert held.allowed
    revoked = await engine.session_keys.issue(
        policy_hash=engine.policy_hash, agent_id="a2", ttl_seconds=3600, max_cumulative_sompi=500
    )
    await engine.session_keys.revoke(revoked.session_key_id)
    db.close()

    engine2, _ = sqlite_engine(path, policy())
    keys = {k.session_key_id: k for k in await engine2.session_keys.list_keys()}
    assert keys[kid].spent_sompi == 200 and keys[kid].reserved_sompi == 100
    assert keys[revoked.session_key_id].revoked is True
    assert (await engine2.evaluate(req(1, session_key_id=revoked.session_key_id))).reason == "session_key_revoked"
    assert (await engine2.evaluate(req(201, session_key_id=kid))).reason == "session_key_budget_exceeded"
    assert (await engine2.evaluate(req(200, session_key_id=kid))).allowed
    assert held.reservation_id
    await engine2.release(held.reservation_id)
    assert (await engine2.session_keys.get(kid)).reserved_sompi == 0  # type: ignore[union-attr]


async def test_commit_after_revoke_still_accounts_spent(tmp_path: Path) -> None:
    for backend in (None, SQLiteSessionKeyStore(SQLiteDatabase(tmp_path / "sk.sqlite"))):
        store = SessionKeyStore(backend=backend)
        engine = PolicyEngine(policy(), session_keys=store)
        key = await store.issue(policy_hash=engine.policy_hash, agent_id="a", ttl_seconds=60, max_cumulative_sompi=1000)
        reserved = await engine.evaluate(req(300, session_key_id=key.session_key_id), reserve=True)
        assert reserved.reservation_id
        await store.revoke(key.session_key_id)
        await engine.commit(reserved.reservation_id)
        after = await store.get(key.session_key_id)
        assert after is not None and after.spent_sompi == 300 and after.reserved_sompi == 0
        if backend is not None:
            reloaded = SessionKeyStore(backend=SQLiteSessionKeyStore(SQLiteDatabase(tmp_path / "sk.sqlite")))
            again = await reloaded.get(key.session_key_id)
            assert again is not None and again.spent_sompi == 300 and again.revoked


async def test_sqlite_audit_receipts_and_kill_switches_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "v2.sqlite"
    engine, db = sqlite_engine(path, policy())
    allowed = await engine.evaluate(req(10, agent_id="agent-x"), reserve=True)
    denied = await engine.evaluate(req(10, path="/../etc"))
    assert allowed.allowed and not denied.allowed
    engine.kill_switches.freeze("agent", "agent-x", "ops freeze")
    engine.kill_switches.freeze("global", None, "maintenance")
    db.close()

    engine2, _ = sqlite_engine(path, policy())
    receipts = engine2.audit_log.query()
    assert [r.decision for r in receipts] == ["allow", "deny"]
    assert receipts[0].receipt_id == allowed.details["receipt_id"]
    assert receipts[0].policy_hash == engine.policy_hash and receipts[0].agent_id == "agent-x"
    status = engine2.kill_switches.status()
    assert {(f["scope"], f["target_id"]) for f in status["freezes"]} == {("agent", "agent-x"), ("global", None)}
    assert (await engine2.evaluate(req(10))).reason == "kill_switch_active"
    engine2.kill_switches.unfreeze("global")
    engine3, _ = sqlite_engine(path, policy())
    assert [f["scope"] for f in engine3.kill_switches.status()["freezes"]] == ["agent"]
    assert (await engine3.evaluate(req(10, agent_id="agent-x"))).reason == "kill_switch_active"
    assert (await engine3.evaluate(req(10, agent_id="agent-y"))).allowed


async def test_sqlite_fails_closed_when_corrupt_or_unwritable(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"this is definitely not a sqlite database" * 64)
    with pytest.raises(StoreError):
        SQLiteDatabase(corrupt)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file")
    with pytest.raises(StoreError):
        SQLiteDatabase(blocker / "db.sqlite")

    # Runtime corruption / outage after startup: evaluations deny, never allow.
    path = tmp_path / "live.sqlite"
    engine, db = sqlite_engine(path, policy())
    assert (await engine.evaluate(req(10), reserve=True)).allowed
    db.close()
    decision = await engine.evaluate(req(10), reserve=True)
    assert not decision.allowed and decision.reason in {"ledger_unavailable", "audit_unavailable"}
    assert (await engine.evaluate(req(10))).allowed is False

    # App startup with an unusable DB path fails closed for v2.
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"garbage" * 100)
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2"}))
    app = create_app(_settings(tmp_path, GATEKEEPER_POLICY_PATH=manifest, GATEKEEPER_V2_DB_PATH=bad), auto_wire=False)
    async with _client(app) as client:
        res = await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 5})
        assert res.status_code == 200 and res.json()["allowed"] is False
        assert (await client.get("/v2/kill-switch/status", headers=AUTH)).status_code == 503


async def test_app_uses_configured_policy_path_and_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GATEKEEPER_POLICY_PATH", raising=False)
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2", "max_per_call_sompi": 50}))
    db_path = tmp_path / "state" / "v2.sqlite"
    settings = _settings(tmp_path, GATEKEEPER_POLICY_PATH=manifest, GATEKEEPER_V2_DB_PATH=db_path)
    assert settings.policy_path == manifest and settings.v2_db_path == db_path
    app = create_app(settings, auto_wire=False)
    async with _client(app) as client:
        assert (await client.get("/v2/policy", headers=AUTH)).json()["enabled"] is True
        over = await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 51})
        assert over.json()["reason"] == "per_call_sompi_exceeded"
        ok = await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 5, "reserve": True})
        assert ok.json()["allowed"] is True
    assert db_path.is_file()
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM audit_receipts").fetchone()[0] == 2
    conn.close()


# --------------------------------------------------------------------------------------------------------------------
# Audit receipts and export
# --------------------------------------------------------------------------------------------------------------------


async def test_audit_receipt_hash_is_deterministic_and_binds_policy() -> None:
    engine = PolicyEngine(policy(), clock=Clock())
    decision = await engine.evaluate(req(42, session_key_id=None, merchant_id="m1"), reserve=True)
    receipt = engine.audit_log.get(decision.details["receipt_id"])
    assert receipt is not None
    assert receipt.receipt_hash == compute_receipt_hash(receipt.decision_payload())
    assert receipt.receipt_hash.startswith("sha256:")
    assert receipt.policy_hash == engine.policy_hash
    assert receipt.amount_sompi == 42 and receipt.merchant_id == "m1" and receipt.origin == ORIGIN
    assert receipt.decision_timestamp == NOW and receipt.reservation_id == decision.reservation_id
    assert isinstance(engine.audit_log, InMemoryAuditLog)


async def test_settlement_binding_on_commit_and_post_commit() -> None:
    engine = PolicyEngine(policy())
    key = await engine.session_keys.issue(
        policy_hash=engine.policy_hash, agent_id="ag", ttl_seconds=60, max_cumulative_sompi=10_000
    )
    a = await engine.evaluate(req(10, session_key_id=key.session_key_id), reserve=True)
    assert a.reservation_id
    await engine.commit(a.reservation_id, txid="ab" * 32)
    ra = engine.receipt_for_reservation(a.reservation_id)
    assert ra is not None and ra.txid == "ab" * 32 and ra.session_key_id == key.session_key_id and ra.agent_id == "ag"
    decision_hash = ra.receipt_hash
    rb = engine.attach_settlement(ra.receipt_id, zk_receipt_id="zk-123")
    assert rb.zk_receipt_id == "zk-123" and rb.txid == "ab" * 32 and rb.receipt_hash == decision_hash

    b = await engine.evaluate(req(10), reserve=True)
    assert b.reservation_id
    await engine.commit(b.reservation_id)
    rb2 = engine.attach_settlement(b.details["receipt_id"], txid="cd" * 32, zk_receipt_id="zk-9")
    assert rb2.txid == "cd" * 32 and rb2.zk_receipt_id == "zk-9"


async def test_audit_endpoints_filters_jsonl_settlement_and_auth(tmp_path: Path) -> None:
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2", "max_per_call_sompi": 100}))
    app = create_app(
        _settings(tmp_path, GATEKEEPER_POLICY_PATH=manifest, GATEKEEPER_V2_DB_PATH=tmp_path / "v2.sqlite"),
        auto_wire=False,
    )
    async with _client(app) as client:
        for method, url in (
            ("GET", "/v2/audit/receipts"),
            ("POST", "/v2/audit/receipts/x/settlement"),
            ("GET", "/v2/kill-switch/status"),
            ("POST", "/v2/kill-switch/freeze"),
            ("POST", "/v2/kill-switch/unfreeze"),
            ("POST", "/v2/circuit-breaker/report-outcome"),
            ("POST", "/v2/circuit-breaker/reset"),
        ):
            assert (await client.request(method, url, json={})).status_code == 401
            assert (
                await client.request(method, url, json={}, headers={ORIGIN_TOKEN_HEADER: "x" * 40})
            ).status_code == 403

        a = await client.post(
            "/v2/policy/evaluate",
            headers=AUTH,
            json={"amount_sompi": 10, "origin": ORIGIN, "agent_id": "a1", "reserve": True},
        )
        await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 500, "agent_id": "a2"})
        rid = a.json()["reservation_id"]
        commit = await client.post(
            "/v2/policy/commit", headers=AUTH, json={"reservation_id": rid, "txid": "ff" * 32, "zk_receipt_id": "zk-1"}
        )
        assert commit.status_code == 200 and commit.json()["txid"] == "ff" * 32
        receipt_id = commit.json()["receipt_id"]

        allev = (await client.get("/v2/audit/receipts", headers=AUTH)).json()
        assert allev["count"] == 2
        only_deny = (await client.get("/v2/audit/receipts", headers=AUTH, params={"decision": "deny"})).json()
        assert only_deny["count"] == 1 and only_deny["receipts"][0]["reason"] == "per_call_sompi_exceeded"
        by_agent = (await client.get("/v2/audit/receipts", headers=AUTH, params={"agent_id": "a1"})).json()
        assert by_agent["count"] == 1 and by_agent["receipts"][0]["zk_receipt_id"] == "zk-1"
        limited = (await client.get("/v2/audit/receipts", headers=AUTH, params={"limit": 1})).json()
        assert limited["count"] == 1
        future = (await client.get("/v2/audit/receipts", headers=AUTH, params={"since": time.time() + 3600})).json()
        assert future["count"] == 0

        jsonl = await client.get("/v2/audit/receipts", headers=AUTH, params={"format": "jsonl"})
        assert jsonl.status_code == 200 and jsonl.headers["content-type"].startswith("application/x-ndjson")
        lines = [json.loads(line) for line in jsonl.text.splitlines()]
        assert len(lines) == 2 and {line["decision"] for line in lines} == {"allow", "deny"}
        for line in lines:
            payload = {k: v for k, v in line.items() if k not in {"txid", "zk_receipt_id", "receipt_hash"}}
            assert line["receipt_hash"] == compute_receipt_hash(payload)

        settle = await client.post(
            f"/v2/audit/receipts/{receipt_id}/settlement", headers=AUTH, json={"txid": "ff" * 32}
        )
        assert settle.status_code == 200
        conflict = await client.post(f"/v2/audit/receipts/{receipt_id}/settlement", headers=AUTH, json={"txid": "00"})
        assert conflict.status_code == 409
        missing = await client.post("/v2/audit/receipts/gar_missing/settlement", headers=AUTH, json={"txid": "00"})
        assert missing.status_code == 404
        empty = await client.post(f"/v2/audit/receipts/{receipt_id}/settlement", headers=AUTH, json={})
        assert empty.status_code == 422


# --------------------------------------------------------------------------------------------------------------------
# Kill-switch latency gate
# --------------------------------------------------------------------------------------------------------------------


class _ActiveWorkers:
    """Concurrent workers synchronized by their evaluations, independent of CI wall-clock speed."""

    COUNT = 8

    def __init__(self, engine: PolicyEngine, **kw: Any) -> None:
        self.engine = engine
        self.kw = kw
        self.triggered = False
        self.before: list[Any] = []
        self.after: list[list[Any]] = [[] for _ in range(self.COUNT)]
        self.ready = asyncio.Event()
        self.tasks: list[asyncio.Task[None]] = []

    async def _worker(self, index: int) -> None:
        first = True
        while len(self.after[index]) < 2:
            started_after_trigger = self.triggered
            decision = await self.engine.evaluate(req(1, **self.kw))
            if started_after_trigger:
                self.after[index].append(decision)
            if first:
                self.before.append(decision)
                first = False
                if len(self.before) == self.COUNT:
                    self.ready.set()
            await asyncio.sleep(0)

    async def __aenter__(self) -> _ActiveWorkers:
        self.tasks = [asyncio.create_task(self._worker(i)) for i in range(self.COUNT)]
        try:
            await self._wait(self.ready.wait())
            assert all(d.allowed for d in self.before)
        except BaseException:
            await self._close()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    async def _close(self) -> None:
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _wait(self, awaitable: Any) -> None:
        # Generous guard against a hung test; correctness is checked per worker, not by elapsed time.
        waiter = asyncio.ensure_future(awaitable)
        try:
            done, _ = await asyncio.wait({waiter}, timeout=10)
            if not done:
                pytest.fail("workers did not complete their evaluations")
            waiter.result()
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

    async def assert_halted(self, reason: str) -> None:
        self.triggered = True
        await self._wait(asyncio.gather(*self.tasks))
        # Every worker must be denied from its first evaluation after the freeze or trip.
        for decisions in self.after:
            assert len(decisions) == 2
            assert all((not d.allowed) and d.reason == reason for d in decisions)


async def _evaluate_immediately(engine: PolicyEngine, requests: list[EvaluationRequest]) -> list[Any]:
    """Run concurrent evaluations and require completion within a bounded number of event-loop turns."""
    tasks = [asyncio.create_task(engine.evaluate(request)) for request in requests]
    try:
        for _ in range(100):
            if all(task.done() for task in tasks):
                return [task.result() for task in tasks]
            await asyncio.sleep(0)
        pytest.fail("evaluations did not return denials immediately")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _assert_halts_within_gate(engine: PolicyEngine, trip: Any, reason: str, **kw: Any) -> None:
    async with _ActiveWorkers(engine, **kw) as workers:
        trip()
        await workers.assert_halted(reason)


@pytest.mark.parametrize(
    ("scope", "target", "kw"),
    [("global", None, {}), ("agent", "agent-1", {"agent_id": "agent-1"}), ("session_key", None, {})],
)
async def test_manual_freeze_halts_concurrent_workers_within_gate(scope: str, target: str | None, kw: Any) -> None:
    clock = Clock()
    engine = PolicyEngine(policy(), clock=clock)
    if scope == "session_key":
        key = await engine.session_keys.issue(
            policy_hash=engine.policy_hash, agent_id="agent-1", ttl_seconds=600, max_cumulative_sompi=10**12
        )
        target = key.session_key_id
        kw = {"session_key_id": key.session_key_id}
    await _assert_halts_within_gate(
        engine, lambda: engine.kill_switches.freeze(scope, target, "test"), "kill_switch_active", **kw
    )
    # The freeze and reset take effect without advancing the clock.
    assert clock.now == NOW
    engine.kill_switches.unfreeze(scope, target)
    assert (await engine.evaluate(req(1, **kw))).allowed


async def test_consecutive_5xx_breaker_trips_and_resets_within_gate(tmp_path: Path) -> None:
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2"}))
    clock = Clock()
    engine = PolicyEngine(
        policy(),
        kill_switches=KillSwitchRegistry(config=BreakerConfig(max_consecutive_5xx=3), clock=clock),
        clock=clock,
    )
    app = create_app(_settings(tmp_path), auto_wire=False, policy_engine=engine)
    async with _client(app) as client:
        for code in (500, 200, 502, 503):
            res = await client.post(
                "/v2/circuit-breaker/report-outcome", headers=AUTH, json={"status_code": code, "origin": ORIGIN}
            )
            assert res.status_code == 200 and res.json()["tripped"] == []
        async with _ActiveWorkers(engine) as workers:
            res = await client.post(
                "/v2/circuit-breaker/report-outcome", headers=AUTH, json={"status_code": 504, "origin": ORIGIN}
            )
            assert res.json()["tripped"][0]["kind"] == "consecutive_5xx"
            await workers.assert_halted("circuit_breaker_open")
        status = (await client.get("/v2/kill-switch/status", headers=AUTH)).json()
        assert status["tripped_breakers"]
        reset = await client.post("/v2/circuit-breaker/reset", headers=AUTH, json={"kind": "consecutive_5xx"})
        assert reset.json()["reset"] >= 1
        assert (await engine.evaluate(req(1))).allowed
        assert clock.now == NOW


async def test_denial_burst_breaker_trips_per_agent_and_resets() -> None:
    clock = Clock()
    switches = KillSwitchRegistry(
        config=BreakerConfig(denial_burst_threshold=3, denial_burst_window_sec=10), clock=clock
    )
    engine = PolicyEngine(policy(max_per_call_sompi=5), kill_switches=switches, clock=clock)
    for _ in range(3):
        assert (await engine.evaluate(req(10, agent_id="noisy"))).reason == "per_call_sompi_exceeded"
    results = await _evaluate_immediately(engine, [req(1, agent_id="noisy") for _ in range(16)])
    assert len(results) == 16
    assert all((not r.allowed) and r.reason == "circuit_breaker_open" for r in results)
    assert clock.now == NOW
    tripped = {(t["kind"], t["target"]) for t in switches.status()["tripped_breakers"]}
    assert ("denial_burst", "noisy") in tripped
    assert ("denial_burst", None) not in tripped  # scoped to the offending agent, not global
    switches.reset("denial_burst", "noisy")
    # scoped reset leaves other breakers alone; a global denial-burst trip is no longer created for keyed agents
    switches.reset("denial_burst", "")
    assert (await engine.evaluate(req(1, agent_id="quiet"))).allowed
    switches.reset("denial_burst")
    assert (await engine.evaluate(req(1, agent_id="noisy"))).allowed


async def test_price_spike_streak_breaker_trips_and_resets() -> None:
    clock = Clock()
    switches = KillSwitchRegistry(config=BreakerConfig(price_spike_streak_threshold=2), clock=clock)
    engine = PolicyEngine(policy(max_deviation_bps=100), kill_switches=switches, clock=clock)
    spike = req(200, catalog_baseline_sompi=100)
    assert (await engine.evaluate(spike)).reason == "quote_deviation_exceeded"
    assert (await engine.evaluate(req(100, catalog_baseline_sompi=100))).allowed  # resets the streak
    assert (await engine.evaluate(spike)).reason == "quote_deviation_exceeded"
    assert (await engine.evaluate(spike)).reason == "quote_deviation_exceeded"
    results = await _evaluate_immediately(engine, [req(100, catalog_baseline_sompi=100) for _ in range(16)])
    assert len(results) == 16
    assert all((not r.allowed) and r.reason == "circuit_breaker_open" for r in results)
    assert clock.now == NOW
    switches.reset()
    assert (await engine.evaluate(req(100, catalog_baseline_sompi=100))).allowed


async def test_kill_switch_endpoints_validate_scope(tmp_path: Path) -> None:
    engine = PolicyEngine(policy())
    app = create_app(_settings(tmp_path), auto_wire=False, policy_engine=engine)
    async with _client(app) as client:
        bad = await client.post("/v2/kill-switch/freeze", headers=AUTH, json={"scope": "agent"})
        assert bad.status_code == 422
        ok = await client.post("/v2/kill-switch/freeze", headers=AUTH, json={"scope": "global", "reason": "incident"})
        assert ok.status_code == 200 and ok.json()["frozen"] is True
        assert (await engine.evaluate(req(1))).reason == "kill_switch_active"
        un = await client.post("/v2/kill-switch/unfreeze", headers=AUTH, json={"scope": "global"})
        assert un.json()["was_frozen"] is True
        assert (await engine.evaluate(req(1))).allowed


# --------------------------------------------------------------------------------------------------------------------
# Webhook security and delivery gate
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.com/x",
        "file:///etc/passwd",
        "ftp://hooks.example.com/x",
        "https://127.0.0.1/x",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/x",
        "https://[::1]/x",
        "https://192.168.1.1/x",
        "https://172.16.0.1/x",
        "https://100.64.0.1/x",
        "https://[fc00::1]/x",
        "https://[fe80::1]/x",
        "https://0.0.0.0/x",
        "https://localhost/x",
        "https://user:pw@hooks.example.com/x",
        "https://2130706433/x",
    ],
)
def test_ssrf_rejects_unsafe_webhook_urls(url: str) -> None:
    with pytest.raises(WebhookUrlRejected):
        validate_webhook_url(url, resolver=PUBLIC)


def _private_resolver(ip: str) -> Any:
    def resolve(host: str) -> list[str]:
        return ["8.8.8.8", ip]

    return resolve


def test_ssrf_rejects_private_dns_resolution_and_accepts_public() -> None:
    for private in ("10.1.2.3", "127.0.0.1", "169.254.169.254", "::1", "192.168.0.9"):
        with pytest.raises(WebhookUrlRejected):
            validate_webhook_url("https://hooks.example.com/x", resolver=_private_resolver(private))
    with pytest.raises(WebhookUrlRejected):
        validate_webhook_url("https://hooks.example.com/x", resolver=lambda host: [])
    assert validate_webhook_url("https://hooks.example.com/x", resolver=PUBLIC) == "https://hooks.example.com/x"


class Recorder:
    def __init__(self, statuses: list[int | Exception]) -> None:
        self.statuses = statuses
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    async def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.calls.append((url, body, dict(headers)))
        status = self.statuses.pop(0) if self.statuses else 200
        if isinstance(status, Exception):
            raise status
        return status


async def test_webhook_hmac_signature_and_telegram_slack_formatting() -> None:
    recorder = Recorder([])
    targets = [
        AlertTarget("webhook", "https://hooks.example.com/gk", secret="s3cret"),
        AlertTarget("telegram", "https://api.telegram.org/botTOKEN/sendMessage", chat_id="42"),
        AlertTarget("slack", "https://hooks.slack.com/services/T/B/X"),
    ]
    dispatcher = AlertDispatcher(targets, transport=recorder, resolver=PUBLIC, clock=Clock())
    assert dispatcher.emit("policy_denied", "sha256:abc", reason="denylisted")
    await dispatcher.drain()
    assert len(recorder.calls) == 3 and dispatcher.delivered == 3
    url, body, headers = recorder.calls[0]
    ts = int(headers["X-GateKeeper-Timestamp"])
    assert ts == int(NOW)
    assert verify_signature("s3cret", ts, body, headers["X-GateKeeper-Signature"])
    assert not verify_signature("wrong", ts, body, headers["X-GateKeeper-Signature"])
    assert not verify_signature("s3cret", ts, body + b" ", headers["X-GateKeeper-Signature"])
    assert json.loads(body) == {
        "event_type": "policy_denied",
        "timestamp": NOW,
        "policy_hash": "sha256:abc",
        "details": {"reason": "denylisted"},
    }
    telegram = json.loads(recorder.calls[1][1])
    assert set(telegram) == {"chat_id", "text", "parse_mode"} and telegram["chat_id"] == "42"
    assert "X-GateKeeper-Signature" not in recorder.calls[1][2]
    slack = json.loads(recorder.calls[2][1])
    assert set(slack) == {"text", "blocks"} and isinstance(slack["blocks"], list)
    event = AlertEvent("x", NOW, None)
    assert format_for_target(AlertTarget("webhook", "https://hooks.example.com"), event)["event_type"] == "x"


async def test_dispatcher_rejects_ssrf_targets_at_configuration() -> None:
    with pytest.raises(WebhookUrlRejected):
        AlertDispatcher([AlertTarget("webhook", "https://169.254.169.254/")], resolver=PUBLIC)
    with pytest.raises(WebhookUrlRejected):
        AlertDispatcher([AlertTarget("slack", "https://hooks.slack.internal/")], resolver=lambda h: ["10.0.0.5"])


async def test_bounded_backoff_retries_do_not_block_evaluation() -> None:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await asyncio.sleep(0.2)

    recorder = Recorder([500, TimeoutError("timeout"), 503])
    dispatcher = AlertDispatcher(
        [AlertTarget("webhook", "https://hooks.example.com/gk", secret="k")],
        transport=recorder,
        resolver=PUBLIC,
        max_attempts=3,
        base_delay=0.5,
        sleep=fake_sleep,
    )
    engine = PolicyEngine(policy(denylist=[{"merchant_id": "bad"}]), alerts=dispatcher)
    denied = await engine.evaluate(req(1, merchant_id="bad"))
    assert denied.reason == "denylisted"
    start = time.perf_counter()
    allowed = await engine.evaluate(req(1))
    assert allowed.allowed
    assert time.perf_counter() - start < 0.1  # evaluation only enqueues
    dispatcher.start()
    await dispatcher.stop()
    assert len(recorder.calls) == 3  # one denial event x max 3 attempts
    assert delays[:2] == [0.5, 1.0]
    assert dispatcher.dropped == 1 and dispatcher.delivered == 0

    ok = Recorder([429, 200])
    retry_delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        retry_delays.append(delay)

    d2 = AlertDispatcher(
        [AlertTarget("slack", "https://hooks.slack.com/x")], transport=ok, resolver=PUBLIC, sleep=record_sleep
    )
    d2.emit("policy_denied", None)
    await d2.drain()
    assert d2.delivered == 1 and retry_delays == [0.5]


async def test_budget_milestones_fire_once_per_crossing() -> None:
    recorder = Recorder([])
    dispatcher = AlertDispatcher(
        [AlertTarget("webhook", "https://hooks.example.com/gk")], transport=recorder, resolver=PUBLIC
    )
    engine = PolicyEngine(policy(max_daily_sompi=1000), alerts=dispatcher)
    for amount in (400, 100, 300, 100, 100):
        assert (await engine.evaluate(req(amount), reserve=True)).allowed
    await dispatcher.drain()
    milestones = [json.loads(c[1])["details"]["milestone_pct"] for c in recorder.calls]
    assert milestones == [50, 80, 100]
    assert all(json.loads(c[1])["details"]["window"] == "daily_sompi" for c in recorder.calls)


async def test_alert_triggers_for_denials_quote_blocks_and_trips() -> None:
    recorder = Recorder([])
    dispatcher = AlertDispatcher(
        [AlertTarget("webhook", "https://hooks.example.com/gk")], transport=recorder, resolver=PUBLIC
    )
    engine = PolicyEngine(policy(max_deviation_bps=50), alerts=dispatcher)
    await engine.evaluate(req(1, path="/../x"))
    await engine.evaluate(req(200, catalog_baseline_sompi=100))
    engine.kill_switches.freeze("global")
    engine.notify("kill_switch_frozen", scope="global")
    await engine.evaluate(req(1))
    await dispatcher.drain()
    events = [json.loads(c[1])["event_type"] for c in recorder.calls]
    assert events == ["policy_denied", "quote_deviation_blocked", "kill_switch_frozen", "policy_denied"]
