"""GateKeeper v2 Phase 3 (GK-2.3) Section 5 CI verification gates: escrow timeout & refund drills."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.circuit_breaker import KillSwitchRegistry
from gatekeeper.disputes import DisputeEvidenceBundle, seal_dispute_bundle, verify_dispute_bundle
from gatekeeper.escrow import EscrowError, EscrowManager, SimulatedCovenantAdapter
from gatekeeper.policy import parse_policy
from gatekeeper.policy_engine import EvaluationRequest, PolicyEngine
from gatekeeper.response_auditor import ResponseAuditInput, ResponseAuditPolicy, audit_response
from gatekeeper.session_keys import SessionKeyStore
from gatekeeper.v2_store import SQLiteDatabase, SQLiteEscrowStore, SQLiteSessionKeyStore, StoreError

TOKEN = "t" * 40
SECRET = "s" * 40
NOW = 1_800_000_000.0
ORIGIN = "https://api.example.com"
AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}
GOOD = '{"ok":true,"data":[1,2]}'
GOOD_SHA = hashlib.sha256(GOOD.encode()).hexdigest()


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def policy(**overrides: Any) -> Any:
    return parse_policy({"schema_version": "gatekeeper.policy.v2", **overrides})


class Env:
    def __init__(self, db_path: Path | None = None, secret: str | None = SECRET, clock: Clock | None = None) -> None:
        self.clock = clock or Clock()
        self.db = SQLiteDatabase(db_path) if db_path is not None else None
        self.keys = SessionKeyStore(
            clock=self.clock, backend=SQLiteSessionKeyStore(self.db) if self.db is not None else None
        )
        self.switches = KillSwitchRegistry(db=self.db, clock=self.clock)
        self.engine = PolicyEngine(policy(), session_keys=self.keys, kill_switches=self.switches, clock=self.clock)
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.manager = self._manager(secret)

    def _manager(self, secret: str | None) -> EscrowManager:
        mgr = EscrowManager(
            policy_hash=self.engine.policy_hash,
            session_keys=self.keys,
            kill_switches=self.switches,
            alerts=None,
            backend=SQLiteEscrowStore(self.db) if self.db is not None else None,
            signing_secret=secret,
            clock=self.clock,
            policy_engine=self.engine,
        )
        events = self.events

        class Recorder:
            def emit(self, event_type: str, policy_hash: str | None, **details: Any) -> bool:
                events.append((event_type, details))
                return True

        mgr.alerts = Recorder()  # type: ignore[assignment]
        return mgr

    async def lock(self, **kw: Any) -> Any:
        args: dict[str, Any] = {
            "amount_sompi": 1000,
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

    async def evaluate(self, origin: str = ORIGIN) -> Any:
        return await self.engine.evaluate(EvaluationRequest(amount_sompi=10, origin=origin, path="/v1/data"))


PASSING = {"status_code": 200, "body_text": GOOD, "latency_ms": 20}
STRICT = {
    "require_json": True,
    "required_json_keys": ["ok", "data"],
    "expected_content_sha256": GOOD_SHA,
    "max_latency_ms": 500,
    "require_signature_valid": True,
}
PASSING_SIGNED = {**PASSING, "signature_valid": True}


async def expect_error(coro: Any, code: str) -> EscrowError:
    with pytest.raises(EscrowError) as info:
        await coro
    assert info.value.code == code
    return info.value


# --------------------------------------------------------------------------------------------------------------------
# Response auditor
# --------------------------------------------------------------------------------------------------------------------


def test_audit_policy_is_strict_and_frozen() -> None:
    p = ResponseAuditPolicy()
    assert p.require_2xx and p.require_non_empty and not p.require_json
    with pytest.raises(Exception):  # noqa: B017
        ResponseAuditPolicy(unknown=1)  # type: ignore[call-arg]
    with pytest.raises(Exception):  # noqa: B017
        ResponseAuditPolicy(max_latency_ms=0)
    with pytest.raises(Exception):  # noqa: B017
        ResponseAuditPolicy(max_latency_ms=True)
    with pytest.raises(Exception):  # noqa: B017
        ResponseAuditPolicy(expected_content_sha256=GOOD_SHA.upper())
    with pytest.raises(Exception):  # noqa: B017
        ResponseAuditPolicy(allowed_statuses=(404,))
    assert ResponseAuditPolicy(require_2xx=False, allowed_statuses=(404,)).allowed_statuses == (404,)
    with pytest.raises(Exception):  # noqa: B017
        p.require_2xx = False  # type: ignore[misc]


@pytest.mark.parametrize(
    ("policy_kw", "response", "expected"),
    [
        ({}, {"status_code": 200, "body_text": "x"}, ()),
        ({}, {"timed_out": True}, ("upstream_timeout", "empty_payload")),
        ({}, {"status_code": 503, "body_text": "x"}, ("non_2xx_status",)),
        ({}, {"status_code": 200, "body_text": ""}, ("empty_payload",)),
        ({"require_json": True}, {"status_code": 200, "body_text": "{bad"}, ("invalid_json",)),
        ({"required_json_keys": ["a"]}, {"status_code": 200, "body_text": '{"b":1}'}, ("missing_json_keys",)),
        ({"required_json_keys": ["a"]}, {"status_code": 200, "body_text": "[1]"}, ("missing_json_keys",)),
        (
            {"expected_content_sha256": GOOD_SHA},
            {"status_code": 200, "body_text": "other"},
            ("content_hash_mismatch",),
        ),
        ({"max_latency_ms": 100}, {"status_code": 200, "body_text": "x", "latency_ms": 101}, ("latency_sla_exceeded",)),
        ({"max_latency_ms": 100}, {"status_code": 200, "body_text": "x"}, ("latency_sla_exceeded",)),
        ({"require_signature_valid": True}, {"status_code": 200, "body_text": "x"}, ("signature_invalid",)),
        (
            {"require_signature_valid": True},
            {"status_code": 200, "body_text": "x", "signature_valid": False},
            ("signature_invalid",),
        ),
        ({"require_2xx": False, "allowed_statuses": [200, 404]}, {"status_code": 404, "body_text": "x"}, ()),
    ],
)
def test_audit_failure_modes(policy_kw: dict[str, Any], response: dict[str, Any], expected: tuple[str, ...]) -> None:
    result = audit_response(ResponseAuditPolicy(**policy_kw), response, clock=lambda: NOW)
    assert result.failures == expected
    assert result.passed is (not expected)
    assert result.audited_at == NOW


def test_audit_body_forms_and_malformed_fail_closed() -> None:
    p = ResponseAuditPolicy(expected_content_sha256=GOOD_SHA)
    raw = GOOD.encode()
    for resp in (
        ResponseAuditInput(status_code=200, body_bytes=raw),
        {"status_code": 200, "body_base64": base64.b64encode(raw).decode()},
        {"status_code": 200, "body_sha256": GOOD_SHA, "body_length": len(raw)},
    ):
        assert audit_response(p, resp).passed
    for bad in (
        {"status_code": 200, "body_text": GOOD, "body_base64": "eA=="},
        {"status_code": 200, "body_base64": "!!!"},
        {"status_code": 200, "body_text": GOOD, "body_sha256": "0" * 64},
        {"status_code": "200", "body_text": GOOD},
        {"status_code": True, "body_text": GOOD},
        {"status_code": 200, "body_text": GOOD, "latency_ms": -1},
        {"status_code": 200, "body_text": GOOD, "timed_out": "yes"},
        {"status_code": 200, "body_text": GOOD, "signature_valid": 1},
        {"status_code": 200, "body_text": GOOD, "extra": 1},
        {"status_code": 200, "body_length": -5},
    ):
        result = audit_response(p, bad)
        assert not result.passed and "malformed_input" in result.failures, bad
    assert not audit_response(p, "nonsense").passed  # type: ignore[arg-type]
    # deterministic
    a = audit_response(p, {"status_code": 500, "body_text": ""}, clock=lambda: NOW)
    b = audit_response(p, {"status_code": 500, "body_text": ""}, clock=lambda: NOW)
    assert a == b


# --------------------------------------------------------------------------------------------------------------------
# Happy-path audited release drill
# --------------------------------------------------------------------------------------------------------------------


async def test_happy_path_audited_release_and_replay_protection() -> None:
    env = Env()
    rec = await env.lock(audit_policy=STRICT)
    assert rec.state == "locked" and rec.timeout_at == NOW + 60 and rec.policy_hash == env.engine.policy_hash
    assert rec.lock_txid == SimulatedCovenantAdapter().lock_funds(
        rec.escrow_id, rec.buyer_address, rec.merchant_address, rec.amount_sompi
    )
    released, result, bundle = await env.manager.release_after_audit(rec.escrow_id, PASSING_SIGNED)
    assert result.passed and bundle is None
    assert released.state == "released" and released.release_txid and released.audit_result == result
    assert result.observed_sha256 == GOOD_SHA
    await expect_error(env.manager.release_after_audit(rec.escrow_id, PASSING_SIGNED), "escrow_terminal")
    await expect_error(env.manager.refund_on_timeout(rec.escrow_id), "escrow_terminal")
    env.clock.now += 1000
    await expect_error(env.manager.refund_on_timeout(rec.escrow_id), "escrow_terminal")
    assert (await env.manager.get(rec.escrow_id)).state == "released"
    assert (await env.evaluate()).allowed


# --------------------------------------------------------------------------------------------------------------------
# Failed-delivery timeout refund drill
# --------------------------------------------------------------------------------------------------------------------


async def test_failed_delivery_timeout_refund_drill() -> None:
    env = Env()
    rec = await env.lock()
    await expect_error(env.manager.refund_on_timeout(rec.escrow_id), "escrow_not_expired")
    env.clock.now = rec.timeout_at - 0.001
    await expect_error(env.manager.refund_on_timeout(rec.escrow_id), "escrow_not_expired")
    env.clock.now = rec.timeout_at
    await expect_error(env.manager.release_after_audit(rec.escrow_id, PASSING), "escrow_expired")
    refunded = await env.manager.refund_on_timeout(rec.escrow_id)
    assert refunded.state == "refunded"
    assert refunded.refund_txid == SimulatedCovenantAdapter().refund_to_buyer(
        rec.escrow_id, rec.lock_txid, rec.buyer_address, rec.amount_sompi
    )
    await expect_error(env.manager.refund_on_timeout(rec.escrow_id), "escrow_terminal")
    await expect_error(env.manager.release_after_audit(rec.escrow_id, PASSING), "escrow_terminal")


# --------------------------------------------------------------------------------------------------------------------
# Automated response audit & dispute trigger drills
# --------------------------------------------------------------------------------------------------------------------

FAILING_CASES: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    ("upstream_timeout", STRICT, {"timed_out": True}),
    ("non_2xx_status", STRICT, {**PASSING_SIGNED, "status_code": 502}),
    ("empty_payload", STRICT, {**PASSING_SIGNED, "body_text": ""}),
    ("invalid_json", STRICT, {**PASSING_SIGNED, "body_text": "{not json"}),
    ("missing_json_keys", STRICT, {**PASSING_SIGNED, "body_text": '{"ok":true}'}),
    ("content_hash_mismatch", STRICT, {**PASSING_SIGNED, "body_text": '{"ok":true,"data":[1,3]}'}),
    ("latency_sla_exceeded", STRICT, {**PASSING_SIGNED, "latency_ms": 501}),
    ("signature_invalid", STRICT, {**PASSING, "signature_valid": False}),
]


@pytest.mark.parametrize(("code", "audit_policy", "response"), FAILING_CASES, ids=[c[0] for c in FAILING_CASES])
async def test_audit_failure_triggers_signed_dispute_pauses_origin_and_refunds(
    code: str, audit_policy: dict[str, Any], response: dict[str, Any]
) -> None:
    env = Env()
    rec = await env.lock(audit_policy=audit_policy)
    assert (await env.evaluate()).allowed
    started = time.perf_counter()
    disputed, result, bundle = await env.manager.release_after_audit(rec.escrow_id, response)
    decision = await env.evaluate()
    elapsed = time.perf_counter() - started
    assert disputed.state == "disputed" and not result.passed and bundle is not None
    assert code in result.failures and bundle.failure_reasons == result.failures
    assert disputed.dispute_id == bundle.dispute_id
    assert bundle.signature.startswith("hmac-sha256:")
    assert verify_dispute_bundle(bundle, SECRET)
    assert verify_dispute_bundle(bundle.to_dict(), SECRET)
    assert not verify_dispute_bundle(bundle, "x" * 40)
    assert not verify_dispute_bundle(bundle)
    tampered = replace(bundle, amount_sompi=bundle.amount_sompi + 1)
    assert not verify_dispute_bundle(tampered, SECRET)
    resealed_tamper = {**bundle.to_dict(), "origin": "https://evil.example.com"}
    assert not verify_dispute_bundle(resealed_tamper, SECRET)
    assert not verify_dispute_bundle({"dispute_id": "x"}, SECRET)
    # origin paused immediately (< 500 ms gate)
    assert not decision.allowed and decision.reason == "circuit_breaker_open"
    assert decision.details["kind"] == "dispute_audit_failed"
    assert elapsed < 0.5
    assert (await env.evaluate("https://other.example.com")).allowed
    assert [e[0] for e in env.events] == ["dispute_triggered"]
    # cannot release a disputed escrow; post-dispute refund succeeds before timeout
    await expect_error(env.manager.release_after_audit(rec.escrow_id, PASSING_SIGNED), "escrow_disputed")
    refunded = await env.manager.refund_on_timeout(rec.escrow_id)
    assert refunded.state == "refunded" and refunded.refund_txid
    assert (await env.manager.get_dispute(bundle.dispute_id)) == bundle


async def test_unkeyed_dispute_bundle_uses_content_digest() -> None:
    env = Env(secret=None)
    rec = await env.lock()
    _, _, bundle = await env.manager.release_after_audit(rec.escrow_id, {"status_code": 500, "body_text": "x"})
    assert bundle is not None and bundle.signature == bundle.bundle_hash and bundle.signature.startswith("sha256:")
    assert verify_dispute_bundle(bundle)
    assert not verify_dispute_bundle(bundle, SECRET)
    assert not verify_dispute_bundle(replace(bundle, path="/other"))
    assert verify_dispute_bundle(seal_dispute_bundle(replace(bundle, bundle_hash="", signature="")))


async def test_dispute_bundle_is_deterministic_for_same_inputs() -> None:
    bundles = []
    for _ in range(2):
        env = Env()
        rec = await env.lock()
        fixed = replace(rec, escrow_id="esc_" + "a" * 32, lock_txid="b" * 64)
        env.manager._escrows[fixed.escrow_id] = fixed  # noqa: SLF001
        _, _, bundle = await env.manager.release_after_audit(fixed.escrow_id, {"status_code": 500, "body_text": "x"})
        bundles.append(bundle)
    assert bundles[0] == bundles[1]
    assert isinstance(bundles[0], DisputeEvidenceBundle)


async def test_lock_after_dispute_on_same_origin_is_refused() -> None:
    env = Env()
    rec = await env.lock()
    await env.manager.release_after_audit(rec.escrow_id, {"status_code": 500, "body_text": "x"})
    await expect_error(env.lock(), "circuit_breaker_open")
    env.switches.reset("dispute_audit_failed", ORIGIN)
    assert (await env.lock()).state == "locked"


# --------------------------------------------------------------------------------------------------------------------
# Session key binding, kill switches
# --------------------------------------------------------------------------------------------------------------------


async def test_lock_binds_agent_to_session_key_and_fails_closed() -> None:
    env = Env()
    key = await env.keys.issue(
        policy_hash=env.engine.policy_hash, agent_id="agentA", ttl_seconds=3600, max_cumulative_sompi=10_000
    )
    rec = await env.lock(session_key_id=key.session_key_id)
    assert rec.agent_id == "agentA"
    rec = await env.lock(session_key_id=key.session_key_id, agent_id="agentA")
    assert rec.agent_id == "agentA"
    for spoof in ("zzz", "agentB", "AGENTA"):
        await expect_error(env.lock(session_key_id=key.session_key_id, agent_id=spoof), "session_key_agent_mismatch")
    await expect_error(env.lock(session_key_id="sk_unknown"), "session_key_unknown")
    env.switches.freeze("agent", "agentA")
    await expect_error(env.lock(session_key_id=key.session_key_id), "kill_switch_active")
    # The engine checks freezes before the agent binding; either way the spoofed lock is denied (fail closed).
    await expect_error(env.lock(session_key_id=key.session_key_id, agent_id="zzz"), "kill_switch_active")
    env.switches.unfreeze("agent", "agentA")
    await env.keys.revoke(key.session_key_id)
    await expect_error(env.lock(session_key_id=key.session_key_id), "session_key_revoked")
    short = await env.keys.issue(
        policy_hash=env.engine.policy_hash, agent_id="agentC", ttl_seconds=5, max_cumulative_sompi=10
    )
    env.clock.now += 6
    await expect_error(env.lock(session_key_id=short.session_key_id), "session_key_expired")


async def test_lock_validates_inputs() -> None:
    env = Env()
    for kw, code in (
        ({"amount_sompi": 0}, "invalid_amount"),
        ({"amount_sompi": True}, "invalid_amount"),
        ({"timeout_seconds": 0}, "invalid_timeout"),
        ({"origin": "ftp://x"}, "invalid_origin"),
        ({"path": "/../etc"}, "invalid_path"),
        ({"path": 5}, "invalid_path"),
        ({"buyer_address": " bad"}, "invalid_address"),
        ({"audit_policy": {"max_latency_ms": -1}}, "invalid_audit_policy"),
        ({"audit_policy": {"bogus": 1}}, "invalid_audit_policy"),
    ):
        err = await expect_error(env.lock(**kw), code)
        assert err.status == 422


# --------------------------------------------------------------------------------------------------------------------
# Concurrency
# --------------------------------------------------------------------------------------------------------------------


async def test_concurrent_release_refund_race_allows_one_terminal_transition() -> None:
    env = Env()
    rec = await env.lock()
    env.clock.now = rec.timeout_at + 1  # expired: releases fail, refunds race
    results = await asyncio.gather(
        *(env.manager.refund_on_timeout(rec.escrow_id) for _ in range(10)),
        *(env.manager.release_after_audit(rec.escrow_id, PASSING) for _ in range(10)),
        return_exceptions=True,
    )
    wins = [r for r in results if not isinstance(r, BaseException)]
    assert len(wins) == 1 and (await env.manager.get(rec.escrow_id)).state == "refunded"

    env2 = Env()
    rec2 = await env2.lock()
    results = await asyncio.gather(
        *(env2.manager.release_after_audit(rec2.escrow_id, PASSING) for _ in range(10)),
        *(env2.manager.release_after_audit(rec2.escrow_id, {"status_code": 500, "body_text": "x"}) for _ in range(10)),
        return_exceptions=True,
    )
    wins = [r for r in results if not isinstance(r, BaseException)]
    assert len(wins) == 1
    final = await env2.manager.get(rec2.escrow_id)
    assert final.state in {"released", "disputed"}
    assert len(await env2.manager.list_disputes()) == (1 if final.state == "disputed" else 0)


# --------------------------------------------------------------------------------------------------------------------
# SQLite restart durability & fail-closed
# --------------------------------------------------------------------------------------------------------------------


async def test_sqlite_restart_durability(tmp_path: Path) -> None:
    db_path = tmp_path / "v2.sqlite"
    env = Env(db_path)
    released = await env.lock(audit_policy=STRICT)
    await env.manager.release_after_audit(released.escrow_id, PASSING_SIGNED)
    disputed = await env.lock(audit_policy=STRICT, agent_id="agentD", origin="https://bad.example.com")
    _, _, bundle = await env.manager.release_after_audit(disputed.escrow_id, {"status_code": 500, "body_text": "x"})
    pending = await env.lock(timeout_seconds=30)
    assert env.db is not None
    env.db.close()

    fresh = Env(db_path, clock=env.clock)
    assert (await fresh.manager.get(released.escrow_id)).state == "released"
    got = await fresh.manager.get(disputed.escrow_id)
    assert got.state == "disputed" and got.agent_id == "agentD" and bundle is not None
    stored = await fresh.manager.get_dispute(bundle.dispute_id)
    assert stored == bundle and verify_dispute_bundle(stored, SECRET)
    # open dispute re-applies the origin pause after restart
    assert not (await fresh.evaluate("https://bad.example.com")).allowed
    assert (await fresh.evaluate()).allowed
    await expect_error(fresh.manager.release_after_audit(released.escrow_id, PASSING_SIGNED), "escrow_terminal")
    fresh.clock.now = pending.timeout_at
    assert (await fresh.manager.refund_on_timeout(pending.escrow_id)).state == "refunded"
    refunded = await fresh.manager.refund_on_timeout(disputed.escrow_id)
    assert refunded.state == "refunded"
    assert fresh.db is not None
    fresh.db.close()
    again = Env(db_path, clock=env.clock)
    assert (await again.manager.get(pending.escrow_id)).state == "refunded"
    assert (await again.manager.get(disputed.escrow_id)).refund_txid == refunded.refund_txid
    assert len(await again.manager.list_escrows()) == 3


async def test_sqlite_outage_fails_closed(tmp_path: Path) -> None:
    env = Env(tmp_path / "v2.sqlite")
    rec = await env.lock()
    assert env.db is not None
    env.db.close()
    with pytest.raises((StoreError, EscrowError)):
        await env.lock()
    with pytest.raises(StoreError):
        await env.manager.release_after_audit(rec.escrow_id, PASSING)
    with pytest.raises(StoreError):
        await env.manager.release_after_audit(rec.escrow_id, {"status_code": 500, "body_text": "x"})
    env.clock.now = rec.timeout_at
    with pytest.raises(StoreError):
        await env.manager.refund_on_timeout(rec.escrow_id)
    assert env.manager._escrows[rec.escrow_id].state == "locked"  # noqa: SLF001


# --------------------------------------------------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------------------------------------------------


def _settings(tmp_path: Path, **kw: Any) -> GateKeeperApiSettings:
    return GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path, GATEKEEPER_ORIGIN_TOKEN=TOKEN, GATEKEEPER_CANARY_ENABLED=False, **kw
    )


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _app(tmp_path: Path, db: bool = True, **kw: Any) -> Any:
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2"}))
    extra: dict[str, Any] = {"GATEKEEPER_POLICY_PATH": manifest, **kw}
    if db:
        extra["GATEKEEPER_V2_DB_PATH"] = tmp_path / "v2.sqlite"
    return create_app(_settings(tmp_path, **extra), auto_wire=False)


LOCK_BODY = {
    "amount_sompi": 1000,
    "buyer_address": "kaspatest:buyer",
    "merchant_address": "kaspatest:merchant",
    "timeout_seconds": 60,
    "origin": ORIGIN,
    "path": "/v1/data",
    "audit_policy": STRICT,
    "agent_id": "agentT",
}


async def test_http_auth_enforced_on_all_phase3_routes(tmp_path: Path) -> None:
    app = _app(tmp_path)
    eid = "esc_" + "0" * 32
    routes = [
        ("POST", "/v2/escrow/lock"),
        ("GET", "/v2/escrow"),
        ("GET", f"/v2/escrow/{eid}"),
        ("POST", f"/v2/escrow/{eid}/audit-and-release"),
        ("POST", f"/v2/escrow/{eid}/refund"),
        ("GET", "/v2/disputes"),
        ("GET", "/v2/disputes/dsp_" + "0" * 32),
    ]
    async with _client(app) as c:
        for method, path in routes:
            assert (await c.request(method, path, json={})).status_code == 401, path
            assert (await c.request(method, path, json={}, headers={ORIGIN_TOKEN_HEADER: "w" * 40})).status_code == 403


async def test_http_happy_path_release_and_listing(tmp_path: Path) -> None:
    app = _app(tmp_path, GATEKEEPER_DISPUTE_SIGNING_SECRET=SECRET)
    async with _client(app) as c:
        r = await c.post("/v2/escrow/lock", json=LOCK_BODY, headers=AUTH)
        assert r.status_code == 201, r.text
        rec = r.json()
        assert rec["state"] == "locked" and rec["audit_policy"]["required_json_keys"] == ["ok", "data"]
        eid = rec["escrow_id"]
        assert (await c.get(f"/v2/escrow/{eid}", headers=AUTH)).json()["escrow_id"] == eid
        r = await c.post(f"/v2/escrow/{eid}/audit-and-release", json=PASSING_SIGNED, headers=AUTH)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["escrow"]["state"] == "released" and body["audit_result"]["passed"] and body["dispute"] is None
        r = await c.post(f"/v2/escrow/{eid}/audit-and-release", json=PASSING_SIGNED, headers=AUTH)
        assert r.status_code == 409 and r.json()["error"] == "escrow_terminal"
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 409 and r.json()["error"] == "escrow_terminal"
        listed = (await c.get("/v2/escrow", params={"state": "released"}, headers=AUTH)).json()
        assert listed["count"] == 1 and listed["escrows"][0]["escrow_id"] == eid
        assert (await c.get("/v2/escrow", params={"state": "locked"}, headers=AUTH)).json()["count"] == 0
        assert (await c.get("/v2/escrow", params={"origin": ORIGIN, "limit": 5}, headers=AUTH)).json()["count"] == 1
        assert (await c.get("/v2/disputes", headers=AUTH)).json()["count"] == 0


async def test_http_dispute_flow_and_refund(tmp_path: Path) -> None:
    app = _app(tmp_path, GATEKEEPER_DISPUTE_SIGNING_SECRET=SECRET)
    async with _client(app) as c:
        eid = (await c.post("/v2/escrow/lock", json=LOCK_BODY, headers=AUTH)).json()["escrow_id"]
        r = await c.post(
            f"/v2/escrow/{eid}/audit-and-release", json={**PASSING_SIGNED, "body_text": "{bad"}, headers=AUTH
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["escrow"]["state"] == "disputed" and body["dispute"]["verified"] is True
        assert "invalid_json" in body["audit_result"]["failures"]
        did = body["dispute"]["dispute_id"]
        got = (await c.get(f"/v2/disputes/{did}", headers=AUTH)).json()
        assert got["verified"] is True and got["bundle_hash"] == body["dispute"]["bundle_hash"]
        assert (await c.get("/v2/disputes", params={"escrow_id": eid}, headers=AUTH)).json()["count"] == 1
        ev = await c.post("/v2/policy/evaluate", json={"amount_sompi": 5, "origin": ORIGIN}, headers=AUTH)
        assert ev.json()["allowed"] is False and ev.json()["reason"] == "circuit_breaker_open"
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 200 and r.json()["state"] == "refunded" and r.json()["refund_txid"]
        listed = (await c.get("/v2/escrow", params={"state": "refunded", "origin": ORIGIN}, headers=AUTH)).json()
        assert listed["count"] == 1


async def test_http_timeout_rules(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with _client(app) as c:
        eid = (await c.post("/v2/escrow/lock", json={**LOCK_BODY, "timeout_seconds": 1}, headers=AUTH)).json()[
            "escrow_id"
        ]
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 409 and r.json()["error"] == "escrow_not_expired"
        await asyncio.sleep(1.05)
        r = await c.post(f"/v2/escrow/{eid}/audit-and-release", json=PASSING_SIGNED, headers=AUTH)
        assert r.status_code == 409 and r.json()["error"] == "escrow_expired"
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 200 and r.json()["state"] == "refunded"


@pytest.mark.parametrize(
    "bad",
    [
        {**LOCK_BODY, "amount_sompi": 0},
        {**LOCK_BODY, "amount_sompi": "1000"},
        {**LOCK_BODY, "amount_sompi": True},
        {**LOCK_BODY, "timeout_seconds": 0},
        {**LOCK_BODY, "timeout_seconds": 1.5},
        {**LOCK_BODY, "origin": "ftp://bad"},
        {**LOCK_BODY, "path": "/a/../../etc"},
        {**LOCK_BODY, "extra": 1},
        {**LOCK_BODY, "audit_policy": {"max_latency_ms": 0}},
        {**LOCK_BODY, "audit_policy": {"expected_content_sha256": "XYZ"}},
        {**LOCK_BODY, "audit_policy": {"nope": True}},
        {k: v for k, v in LOCK_BODY.items() if k != "buyer_address"},
    ],
)
async def test_http_lock_malformed_inputs_return_422(tmp_path: Path, bad: dict[str, Any]) -> None:
    app = _app(tmp_path)
    async with _client(app) as c:
        r = await c.post("/v2/escrow/lock", json=bad, headers=AUTH)
        assert r.status_code == 422, r.text


async def test_http_audit_and_query_malformed_inputs(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with _client(app) as c:
        eid = (await c.post("/v2/escrow/lock", json=LOCK_BODY, headers=AUTH)).json()["escrow_id"]
        for bad in (
            {"status_code": 99},
            {"status_code": "200"},
            {"latency_ms": -1},
            {"body_sha256": "abc"},
            {"body_text": "a", "body_base64": "YQ=="},
            {"unknown": 1},
            {"timed_out": "yes"},
        ):
            r = await c.post(f"/v2/escrow/{eid}/audit-and-release", json=bad, headers=AUTH)
            assert r.status_code == 422, (bad, r.text)
        assert (await c.get(f"/v2/escrow/{eid}", headers=AUTH)).json()["state"] == "locked"
        for path in ("/v2/escrow/not-an-id", "/v2/escrow/esc_" + "f" * 32):
            assert (await c.get(path, headers=AUTH)).status_code == 404
        assert (await c.post("/v2/escrow/esc_" + "f" * 32 + "/refund", headers=AUTH)).status_code == 404
        assert (await c.get("/v2/disputes/dsp_" + "f" * 32, headers=AUTH)).status_code == 404
        assert (await c.get("/v2/disputes/bad", headers=AUTH)).status_code == 404
        assert (await c.get("/v2/escrow", params={"state": "weird"}, headers=AUTH)).status_code == 422
        assert (await c.get("/v2/escrow", params={"limit": 0}, headers=AUTH)).status_code == 422
        assert (await c.get("/v2/escrow", params={"origin": "nope"}, headers=AUTH)).status_code == 422
        assert (await c.get("/v2/disputes", params={"limit": 99999}, headers=AUTH)).status_code == 422


async def test_http_session_key_agent_binding(tmp_path: Path) -> None:
    app = _app(tmp_path)
    async with _client(app) as c:
        key = (
            await c.post(
                "/v2/session-keys",
                json={"agent_id": "agentA", "ttl_seconds": 600, "max_cumulative_sompi": 100_000},
                headers=AUTH,
            )
        ).json()
        skid = key["session_key_id"]
        r = await c.post(
            "/v2/escrow/lock",
            json={**{k: v for k, v in LOCK_BODY.items() if k != "agent_id"}, "session_key_id": skid, "agent_id": "zzz"},
            headers=AUTH,
        )
        assert r.status_code == 403 and r.json()["error"] == "session_key_agent_mismatch"
        r = await c.post(
            "/v2/escrow/lock",
            json={**{k: v for k, v in LOCK_BODY.items() if k != "agent_id"}, "session_key_id": skid},
            headers=AUTH,
        )
        assert r.status_code == 201 and r.json()["agent_id"] == "agentA"
        await c.post("/v2/kill-switch/freeze", json={"scope": "agent", "target_id": "agentA"}, headers=AUTH)
        r = await c.post(
            "/v2/escrow/lock",
            json={**{k: v for k, v in LOCK_BODY.items() if k != "agent_id"}, "session_key_id": skid, "agent_id": "zzz"},
            headers=AUTH,
        )
        assert r.status_code == 403
        r = await c.post(
            "/v2/escrow/lock",
            json={**{k: v for k, v in LOCK_BODY.items() if k != "agent_id"}, "session_key_id": skid},
            headers=AUTH,
        )
        assert r.status_code == 403 and r.json()["error"] == "kill_switch_active"


async def test_http_sqlite_restart_durability_and_disabled_without_policy(tmp_path: Path) -> None:
    app = _app(tmp_path, GATEKEEPER_DISPUTE_SIGNING_SECRET=SECRET)
    async with _client(app) as c:
        eid = (await c.post("/v2/escrow/lock", json=LOCK_BODY, headers=AUTH)).json()["escrow_id"]
        did = (
            await c.post(
                f"/v2/escrow/{eid}/audit-and-release", json={"status_code": 500, "body_text": "x"}, headers=AUTH
            )
        ).json()["dispute"]["dispute_id"]
    restarted = _app(tmp_path, GATEKEEPER_DISPUTE_SIGNING_SECRET=SECRET)
    async with _client(restarted) as c:
        assert (await c.get(f"/v2/escrow/{eid}", headers=AUTH)).json()["state"] == "disputed"
        assert (await c.get(f"/v2/disputes/{did}", headers=AUTH)).json()["verified"] is True
        ev = await c.post("/v2/policy/evaluate", json={"amount_sompi": 5, "origin": ORIGIN}, headers=AUTH)
        assert ev.json()["reason"] == "circuit_breaker_open"

    disabled = create_app(_settings(tmp_path / "none"), auto_wire=False)
    async with _client(disabled) as c:
        r = await c.post("/v2/escrow/lock", json=LOCK_BODY, headers=AUTH)
        assert r.status_code == 503 and r.json()["error"] == "policy_not_configured"
        assert (await c.get("/healthz")).status_code == 200
