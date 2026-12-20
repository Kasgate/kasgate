"""Regression tests for GateKeeper v2 Phase 2 QA findings (agent attribution and settlement id validation)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.circuit_breaker import BreakerConfig, KillSwitchRegistry
from gatekeeper.policy import parse_policy
from gatekeeper.policy_engine import EvaluationRequest, PolicyEngine

TOKEN = "t" * 40
AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}
ORIGIN = "https://api.example.com"


def req(amount: int = 10, **kw: Any) -> EvaluationRequest:
    kw.setdefault("origin", ORIGIN)
    return EvaluationRequest(amount_sompi=amount, **kw)


async def _key_for(engine: PolicyEngine, agent: str) -> str:
    key = await engine.session_keys.issue(
        policy_hash=engine.policy_hash, agent_id=agent, ttl_seconds=600, max_cumulative_sompi=10**9
    )
    return key.session_key_id


async def test_spoofed_agent_id_cannot_bypass_agent_kill_switch() -> None:
    engine = PolicyEngine(parse_policy({"schema_version": "gatekeeper.policy.v2"}))
    kid = await _key_for(engine, "agentA")
    engine.kill_switches.freeze("agent", "agentA", "ops")
    spoof = await engine.evaluate(req(session_key_id=kid, agent_id="zzz"), reserve=True)
    assert not spoof.allowed and spoof.reason == "kill_switch_active"
    mismatch = await engine.evaluate(req(session_key_id=kid, agent_id="zzz"))
    assert not mismatch.allowed
    engine.kill_switches.unfreeze("agent", "agentA")
    denied = await engine.evaluate(req(session_key_id=kid, agent_id="other"), reserve=True)
    assert not denied.allowed and denied.reason == "session_key_agent_mismatch" and denied.reservation_id is None
    ok = await engine.evaluate(req(session_key_id=kid, agent_id="agentA"), reserve=True)
    assert ok.allowed
    receipts = engine.audit_log.query()
    assert receipts[0].agent_id == "agentA"
    assert all(r.agent_id == "agentA" for r in receipts)


async def test_spoofed_agent_id_cannot_bypass_agent_kill_switch_over_http(tmp_path: Path) -> None:
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2"}))
    settings = GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path,
        GATEKEEPER_ORIGIN_TOKEN=TOKEN,
        GATEKEEPER_CANARY_ENABLED=False,
        GATEKEEPER_POLICY_PATH=manifest,
    )
    app = create_app(settings, auto_wire=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        issued = await client.post(
            "/v2/session-keys",
            headers=AUTH,
            json={"agent_id": "agentA", "ttl_seconds": 600, "max_cumulative_sompi": 1000},
        )
        kid = issued.json()["session_key_id"]
        frozen = await client.post(
            "/v2/kill-switch/freeze", headers=AUTH, json={"scope": "agent", "target_id": "agentA"}
        )
        assert frozen.status_code == 200
        body = {"amount_sompi": 5, "origin": ORIGIN, "session_key_id": kid, "agent_id": "zzz", "reserve": True}
        res = (await client.post("/v2/policy/evaluate", headers=AUTH, json=body)).json()
        assert res["allowed"] is False and res["reason"] in {"kill_switch_active", "session_key_agent_mismatch"}
        await client.post("/v2/kill-switch/unfreeze", headers=AUTH, json={"scope": "agent", "target_id": "agentA"})
        res = (await client.post("/v2/policy/evaluate", headers=AUTH, json=body)).json()
        assert res["allowed"] is False and res["reason"] == "session_key_agent_mismatch"
        receipts = (await client.get("/v2/audit/receipts", headers=AUTH, params={"agent_id": "agentA"})).json()
        assert receipts["count"] == 2


async def test_agent_mismatch_denials_count_toward_bound_agents_burst_breaker() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(denial_burst_threshold=3, denial_burst_window_sec=60))
    engine = PolicyEngine(parse_policy({"schema_version": "gatekeeper.policy.v2"}), kill_switches=switches)
    kid = await _key_for(engine, "agentA")
    for i in range(3):
        denied = await engine.evaluate(req(session_key_id=kid, agent_id=f"spoof-{i}"))
        assert denied.reason == "session_key_agent_mismatch"
    targets = {(t["kind"], t["target"]) for t in switches.status()["tripped_breakers"]}
    assert ("denial_burst", "agentA") in targets
    assert not any(target is not None and target.startswith("spoof") for _, target in targets)
    after = await engine.evaluate(req(session_key_id=kid))
    assert not after.allowed and after.reason == "circuit_breaker_open"
    assert all(r.agent_id == "agentA" for r in engine.audit_log.query())


async def test_invalid_settlement_ids_return_422_without_committing(tmp_path: Path) -> None:
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2"}))
    settings = GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path,
        GATEKEEPER_ORIGIN_TOKEN=TOKEN,
        GATEKEEPER_CANARY_ENABLED=False,
        GATEKEEPER_POLICY_PATH=manifest,
    )
    app = create_app(settings, auto_wire=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        ev = await client.post(
            "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 5, "origin": ORIGIN, "reserve": True}
        )
        rid = ev.json()["reservation_id"]
        receipt_id = ev.json()["details"]["receipt_id"]
        for bad in (" bad\n ", "abc\x01", "   ", "trail "):
            res = await client.post("/v2/policy/commit", headers=AUTH, json={"reservation_id": rid, "txid": bad})
            assert res.status_code == 422, (bad, res.status_code)
            res = await client.post(
                "/v2/policy/commit", headers=AUTH, json={"reservation_id": rid, "zk_receipt_id": bad}
            )
            assert res.status_code == 422
            res = await client.post(f"/v2/audit/receipts/{receipt_id}/settlement", headers=AUTH, json={"txid": bad})
            assert res.status_code == 422
        # Reservation was never committed by the rejected requests: a valid retry succeeds.
        ok = await client.post("/v2/policy/commit", headers=AUTH, json={"reservation_id": rid, "txid": "ab" * 32})
        assert ok.status_code == 200 and ok.json()["status"] == "committed" and ok.json()["txid"] == "ab" * 32
