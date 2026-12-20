"""Regression tests for the Testnet-10 findings: escrow locks forward the KAS/USD quote, breakers trip scoped."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.circuit_breaker import BreakerConfig, KillSwitchError, KillSwitchRegistry
from gatekeeper.policy import parse_policy
from gatekeeper.policy_engine import EvaluationRequest, PolicyEngine

TOKEN = "t" * 40
ORIGIN = "https://api.example.com"
OTHER = "https://other.example.com"
AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}
PASSING = {"status_code": 200, "body_text": "ok", "latency_ms": 5}
USD_POLICY = {"max_per_call_usd": "1.00", "max_daily_usd": "10.00", "max_quote_age_sec": 60}

LOCK = {
    "amount_sompi": 100,
    "buyer_address": "kaspatest:buyer",
    "merchant_address": "kaspatest:merchant",
    "timeout_seconds": 60,
    "origin": ORIGIN,
    "path": "/v1/data",
    "agent_id": "agentT",
}


def fresh_quote(**kw: Any) -> dict[str, Any]:
    return {"kas_usd_price": "0.10", "quoted_at": time.time(), **kw}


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


def req(amount: int = 100, **kw: Any) -> EvaluationRequest:
    kw.setdefault("origin", ORIGIN)
    kw.setdefault("path", "/v1/data")
    return EvaluationRequest(amount_sompi=amount, **kw)


# --------------------------------------------------------------------------------------------------------------------
# HIGH: escrow lock forwards the KAS/USD quote when USD caps are active
# --------------------------------------------------------------------------------------------------------------------


async def test_http_usd_caps_lock_without_quote_is_denied(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        r = await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "stale_or_missing_quote"
        r = await c.post("/v2/escrow/lock", json={**LOCK, "kas_usd_price": "0.10"}, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "stale_or_missing_quote"
        assert (await c.get("/v2/escrow", headers=AUTH)).json()["count"] == 0


async def test_http_usd_caps_lock_with_stale_quote_is_denied(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        stale = {"kas_usd_price": "0.10", "quoted_at": time.time() - 3600}
        r = await c.post("/v2/escrow/lock", json={**LOCK, **stale}, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "stale_or_missing_quote"
        assert (await c.get("/v2/escrow", headers=AUTH)).json()["count"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"kas_usd_price": 0.10},
        {"kas_usd_price": "0.1234567890123456789012345678901234"},
        {"quoted_at": True},
        {"expected_usd": 1},
    ],
)
async def test_http_lock_quote_fields_validated_like_evaluate(tmp_path: Path, bad: dict[str, Any]) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        r = await c.post("/v2/escrow/lock", json={**LOCK, **fresh_quote(), **bad}, headers=AUTH)
        assert r.status_code == 422, r.text


async def test_http_usd_caps_fresh_quote_locks_and_releases_after_audit(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        r = await c.post("/v2/escrow/lock", json={**LOCK, **fresh_quote()}, headers=AUTH)
        assert r.status_code == 201, r.text
        rec = r.json()
        assert rec["state"] == "locked" and rec["reservation_id"]
        r = await c.post(f"/v2/escrow/{rec['escrow_id']}/audit-and-release", json=PASSING, headers=AUTH)
        assert r.status_code == 200, r.text
        assert r.json()["escrow"]["state"] == "released" and r.json()["audit_result"]["passed"] is True


async def test_http_usd_caps_fresh_quote_dispute_pauses_origin_and_refunds(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        r = await c.post("/v2/escrow/lock", json={**LOCK, **fresh_quote()}, headers=AUTH)
        assert r.status_code == 201, r.text
        eid = r.json()["escrow_id"]
        r = await c.post(
            f"/v2/escrow/{eid}/audit-and-release", json={"status_code": 500, "body_text": "x"}, headers=AUTH
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["escrow"]["state"] == "disputed" and body["dispute"]["verified"] is True
        started = time.perf_counter()
        ev = await c.post(
            "/v2/policy/evaluate", json={"amount_sompi": 5, "origin": ORIGIN, **fresh_quote()}, headers=AUTH
        )
        assert ev.json()["allowed"] is False and ev.json()["reason"] == "circuit_breaker_open"
        assert ev.json()["details"]["kind"] == "dispute_audit_failed"
        assert time.perf_counter() - started < 0.5
        other = await c.post(
            "/v2/policy/evaluate", json={"amount_sompi": 5, "origin": OTHER, **fresh_quote()}, headers=AUTH
        )
        assert other.json()["allowed"] is True
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 200 and r.json()["state"] == "refunded" and r.json()["refund_txid"]


async def test_http_usd_caps_fresh_quote_timeout_refund(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        r = await c.post("/v2/escrow/lock", json={**LOCK, "timeout_seconds": 1, **fresh_quote()}, headers=AUTH)
        assert r.status_code == 201, r.text
        eid = r.json()["escrow_id"]
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 409 and r.json()["error"] == "escrow_not_expired"
        await asyncio.sleep(1.05)
        r = await c.post(f"/v2/escrow/{eid}/refund", headers=AUTH)
        assert r.status_code == 200 and r.json()["state"] == "refunded"


async def test_http_usd_caps_session_key_over_budget_reports_budget_reason(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, USD_POLICY)) as c:
        key = (
            await c.post(
                "/v2/session-keys",
                json={"agent_id": "agentA", "ttl_seconds": 600, "max_cumulative_sompi": 150},
                headers=AUTH,
            )
        ).json()
        body = {k: v for k, v in LOCK.items() if k != "agent_id"} | {"session_key_id": key["session_key_id"]}
        r = await c.post("/v2/escrow/lock", json={**body, **fresh_quote()}, headers=AUTH)
        assert r.status_code == 201, r.text
        r = await c.post("/v2/escrow/lock", json={**body, **fresh_quote()}, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "session_key_budget_exceeded"


async def test_http_usd_caps_expected_usd_deviation_enforced_on_lock(tmp_path: Path) -> None:
    async with _client(_app(tmp_path, {**USD_POLICY, "max_deviation_bps": 100})) as c:
        # 100,000,000 sompi (1 KAS) at 0.10 USD/KAS is 0.10 USD, above the 0.05 USD the caller expected.
        body = {**LOCK, "amount_sompi": 100_000_000, **fresh_quote(expected_usd="0.05")}
        r = await c.post("/v2/escrow/lock", json=body, headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "quote_deviation_exceeded"


async def test_http_lock_without_usd_caps_still_works_without_quote(tmp_path: Path) -> None:
    async with _client(_app(tmp_path)) as c:
        r = await c.post("/v2/escrow/lock", json=LOCK, headers=AUTH)
        assert r.status_code == 201, r.text


# --------------------------------------------------------------------------------------------------------------------
# MEDIUM: automated breakers are scoped to the offending origin / agent
# --------------------------------------------------------------------------------------------------------------------


def tripped(switches: KillSwitchRegistry) -> set[tuple[str, str | None, str]]:
    return {(t["kind"], t["target"], t["scope"]) for t in switches.status()["tripped_breakers"]}


async def test_consecutive_5xx_trips_only_offending_origin_within_gate() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(max_consecutive_5xx=3))
    engine = PolicyEngine(parse_policy({"schema_version": "gatekeeper.policy.v2"}), kill_switches=switches)
    for code in (500, 200, 502, 503):
        assert switches.report_upstream_outcome(ORIGIN, code) == []
    started = time.perf_counter()
    trips = switches.report_upstream_outcome(ORIGIN, 504)
    blocked = await engine.evaluate(req(1, agent_id="agentB"))
    elapsed = time.perf_counter() - started
    assert [(t.kind, t.target, t.scope) for t in trips] == [("consecutive_5xx", ORIGIN, "origin")]
    assert not blocked.allowed and blocked.reason == "circuit_breaker_open"
    assert elapsed < 0.5
    # isolation: an unrelated origin keeps spending
    assert (await engine.evaluate(req(1, origin=OTHER, agent_id="agentB"))).allowed
    # a request that omits its origin cannot prove it is unrelated, so it fails closed
    omitted = await engine.evaluate(req(1, origin=None, agent_id="agentB"))
    assert not omitted.allowed and omitted.reason == "circuit_breaker_open"
    status = switches.status()
    assert status["scoped_breakers"]["origin"] == status["tripped_breakers"]
    assert status["scoped_breakers"]["global"] == [] and status["scoped_breakers"]["agent"] == []
    assert switches.reset("consecutive_5xx", ORIGIN, "origin") == 1
    assert (await engine.evaluate(req(1))).allowed


async def test_consecutive_5xx_without_origin_falls_back_to_global() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(max_consecutive_5xx=2))
    engine = PolicyEngine(parse_policy({"schema_version": "gatekeeper.policy.v2"}), kill_switches=switches)
    switches.report_upstream_outcome(None, 500)
    trips = switches.report_upstream_outcome(None, 503)
    assert [(t.kind, t.target, t.scope) for t in trips] == [("consecutive_5xx", None, "global")]
    assert (await engine.evaluate(req(1, origin=OTHER))).reason == "circuit_breaker_open"
    assert switches.reset(scope="global") == 1
    assert (await engine.evaluate(req(1, origin=OTHER))).allowed


async def test_denial_burst_trips_only_offending_agent_within_gate() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(denial_burst_threshold=3, denial_burst_window_sec=60))
    engine = PolicyEngine(
        parse_policy({"schema_version": "gatekeeper.policy.v2", "max_per_call_sompi": 5}), kill_switches=switches
    )
    for _ in range(3):
        assert (await engine.evaluate(req(10, agent_id="noisy"))).reason == "per_call_sompi_exceeded"
    assert tripped(switches) == {("denial_burst", "noisy", "agent")}
    started = time.perf_counter()
    results = await asyncio.gather(*(engine.evaluate(req(1, agent_id="noisy")) for _ in range(16)))
    assert time.perf_counter() - started < 0.5
    assert all(r.reason == "circuit_breaker_open" for r in results)
    # isolation: an unrelated agent keeps spending, even on the same origin
    assert (await engine.evaluate(req(1, agent_id="quiet"))).allowed
    # a request that identifies no agent cannot prove it is unrelated, so it fails closed
    anonymous = await engine.evaluate(req(1))
    assert not anonymous.allowed and anonymous.reason == "circuit_breaker_open"
    assert switches.status()["scoped_breakers"]["agent"][0]["target"] == "noisy"
    assert switches.reset("denial_burst", "noisy", "agent") == 1
    assert (await engine.evaluate(req(1, agent_id="noisy"))).allowed


async def test_denial_burst_without_agent_falls_back_to_global() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(denial_burst_threshold=2, denial_burst_window_sec=60))
    engine = PolicyEngine(
        parse_policy({"schema_version": "gatekeeper.policy.v2", "max_per_call_sompi": 5}), kill_switches=switches
    )
    for _ in range(2):
        assert (await engine.evaluate(req(10))).reason == "per_call_sompi_exceeded"
    assert tripped(switches) == {("denial_burst", None, "global")}
    assert (await engine.evaluate(req(1, agent_id="anyone"))).reason == "circuit_breaker_open"


async def test_price_spike_streak_trips_only_offending_origin() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(price_spike_streak_threshold=2))
    engine = PolicyEngine(
        parse_policy({"schema_version": "gatekeeper.policy.v2", "max_deviation_bps": 100}), kill_switches=switches
    )
    spike = req(200, catalog_baseline_sompi=100)
    assert (await engine.evaluate(spike)).reason == "quote_deviation_exceeded"
    assert (await engine.evaluate(req(100, catalog_baseline_sompi=100, origin=OTHER))).allowed
    # an allow on another origin does not clear this origin's streak
    assert (await engine.evaluate(spike)).reason == "quote_deviation_exceeded"
    assert tripped(switches) == {("price_spike_streak", ORIGIN, "origin")}
    assert (await engine.evaluate(req(1))).reason == "circuit_breaker_open"
    assert (await engine.evaluate(req(1, origin=OTHER))).allowed


async def test_scoped_reset_by_scope_and_invalid_scope() -> None:
    switches = KillSwitchRegistry(
        config=BreakerConfig(max_consecutive_5xx=1, denial_burst_threshold=2, price_spike_streak_threshold=1)
    )
    switches.report_upstream_outcome(ORIGIN, 500)
    switches.report_upstream_outcome(None, 500)
    switches.record_denial("noisy", OTHER, "denylisted")
    switches.record_denial("noisy", OTHER, "quote_deviation_exceeded")
    switches.record_denial("noisy", None, "quote_deviation_exceeded")
    assert tripped(switches) == {
        ("consecutive_5xx", ORIGIN, "origin"),
        ("consecutive_5xx", None, "global"),
        ("denial_burst", "noisy", "agent"),
        ("price_spike_streak", OTHER, "origin"),
        ("price_spike_streak", None, "global"),
    }
    with pytest.raises(KillSwitchError):
        switches.reset(scope="session_key")
    assert switches.reset(scope="agent") == 1
    assert switches.reset(scope="origin", target=OTHER) == 1
    assert tripped(switches) == {
        ("consecutive_5xx", ORIGIN, "origin"),
        ("consecutive_5xx", None, "global"),
        ("price_spike_streak", None, "global"),
    }
    assert switches.reset(scope="origin") == 1
    assert switches.reset(scope="global") == 2
    assert switches.status()["tripped_breakers"] == []


async def test_http_scoped_breaker_isolation_status_and_reset(tmp_path: Path) -> None:
    engine = PolicyEngine(
        parse_policy({"schema_version": "gatekeeper.policy.v2", "max_per_call_sompi": 5}),
        kill_switches=KillSwitchRegistry(
            config=BreakerConfig(max_consecutive_5xx=3, denial_burst_threshold=3, denial_burst_window_sec=60)
        ),
    )
    app = create_app(
        GateKeeperApiSettings(
            GATEKEEPER_DATA_DIR=tmp_path, GATEKEEPER_ORIGIN_TOKEN=TOKEN, GATEKEEPER_CANARY_ENABLED=False
        ),
        auto_wire=False,
        policy_engine=engine,
    )
    async with _client(app) as c:
        for _ in range(3):
            r = await c.post(
                "/v2/circuit-breaker/report-outcome", headers=AUTH, json={"status_code": 503, "origin": ORIGIN}
            )
            assert r.status_code == 200
        assert [t["scope"] for t in r.json()["tripped"]] == ["origin"] and r.json()["open"] is True
        for _ in range(3):
            denied = await c.post(
                "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 10, "origin": OTHER, "agent_id": "noisy"}
            )
            assert denied.json()["reason"] == "per_call_sompi_exceeded"
        status = (await c.get("/v2/kill-switch/status", headers=AUTH)).json()
        assert {(t["kind"], t["target"], t["scope"]) for t in status["scoped_breakers"]["origin"]} == {
            ("consecutive_5xx", ORIGIN, "origin")
        }
        assert {(t["kind"], t["target"], t["scope"]) for t in status["scoped_breakers"]["agent"]} == {
            ("denial_burst", "noisy", "agent")
        }
        assert status["scoped_breakers"]["global"] == []

        async def reason(**kw: Any) -> str:
            res = (await c.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 1, **kw})).json()
            return str(res["reason"]) if not res["allowed"] else "allowed"

        assert await reason(origin=ORIGIN, agent_id="quiet") == "circuit_breaker_open"
        assert await reason(origin=OTHER, agent_id="noisy") == "circuit_breaker_open"
        assert await reason(origin=OTHER, agent_id="quiet") == "allowed"

        bad = await c.post("/v2/circuit-breaker/reset", headers=AUTH, json={"scope": "session_key"})
        assert bad.status_code == 422
        reset = await c.post("/v2/circuit-breaker/reset", headers=AUTH, json={"scope": "agent", "target": "noisy"})
        assert reset.json()["reset"] == 1
        assert await reason(origin=OTHER, agent_id="noisy") == "allowed"
        assert await reason(origin=ORIGIN, agent_id="quiet") == "circuit_breaker_open"
        reset = await c.post("/v2/circuit-breaker/reset", headers=AUTH, json={"scope": "origin"})
        assert reset.json()["reset"] == 1
        assert await reason(origin=ORIGIN, agent_id="quiet") == "allowed"


# --------------------------------------------------------------------------------------------------------------------
# QA follow-up: fail closed when origin / agent is omitted while a scoped breaker is open; origin reset normalization
# --------------------------------------------------------------------------------------------------------------------


def _breaker_app(tmp_path: Path, **cfg: Any) -> Any:
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2", **cfg.pop("policy", {})}))
    settings = GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path,
        GATEKEEPER_ORIGIN_TOKEN=TOKEN,
        GATEKEEPER_CANARY_ENABLED=False,
        GATEKEEPER_POLICY_PATH=manifest,
        GATEKEEPER_V2_DB_PATH=tmp_path / "v2.sqlite",
        **cfg,
    )
    return create_app(settings, auto_wire=False)


async def test_http_agent_denial_burst_blocks_requests_without_agent_identity(tmp_path: Path) -> None:
    app = _breaker_app(
        tmp_path,
        policy={"max_per_call_sompi": 5},
        GATEKEEPER_BREAKER_DENIAL_BURST_THRESHOLD=3,
        GATEKEEPER_BREAKER_DENIAL_BURST_WINDOW_SEC=60,
    )
    async with _client(app) as c:
        for _ in range(3):
            r = await c.post(
                "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 10, "origin": ORIGIN, "agent_id": "noisy"}
            )
            assert r.json()["reason"] == "per_call_sompi_exceeded"
        status = (await c.get("/v2/kill-switch/status", headers=AUTH)).json()
        assert {(t["kind"], t["target"]) for t in status["scoped_breakers"]["agent"]} == {("denial_burst", "noisy")}
        started = time.perf_counter()
        anon = (await c.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 1, "origin": ORIGIN})).json()
        assert time.perf_counter() - started < 0.5
        assert anon["allowed"] is False and anon["reason"] == "circuit_breaker_open"
        assert anon["details"]["kind"] == "denial_burst" and anon["details"]["target"] == "noisy"
        healthy = (
            await c.post(
                "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 1, "origin": ORIGIN, "agent_id": "healthy"}
            )
        ).json()
        assert healthy["allowed"] is True


async def _assert_origin_breaker_blocks_missing_origin(c: httpx.AsyncClient, kind: str) -> None:
    status = (await c.get("/v2/kill-switch/status", headers=AUTH)).json()
    assert {(t["kind"], t["target"]) for t in status["scoped_breakers"]["origin"]} == {(kind, ORIGIN)}
    started = time.perf_counter()
    ev = (await c.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 1, "agent_id": "agentT"})).json()
    assert time.perf_counter() - started < 0.5
    assert ev["allowed"] is False and ev["reason"] == "circuit_breaker_open" and ev["details"]["kind"] == kind
    lock_body = {k: v for k, v in LOCK.items() if k != "origin"}
    lock = await c.post("/v2/escrow/lock", headers=AUTH, json=lock_body)
    assert lock.status_code == 403 and lock.json()["error"] == "circuit_breaker_open", lock.text
    other_ev = (
        await c.post(
            "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 1, "agent_id": "agentT", "origin": OTHER}
        )
    ).json()
    assert other_ev["allowed"] is True
    other_lock = await c.post("/v2/escrow/lock", headers=AUTH, json={**lock_body, "origin": OTHER})
    assert other_lock.status_code == 201, other_lock.text


async def test_http_origin_5xx_breaker_blocks_requests_without_origin(tmp_path: Path) -> None:
    async with _client(_breaker_app(tmp_path, GATEKEEPER_BREAKER_MAX_CONSECUTIVE_5XX=3)) as c:
        for _ in range(3):
            r = await c.post(
                "/v2/circuit-breaker/report-outcome", headers=AUTH, json={"status_code": 503, "origin": ORIGIN}
            )
            assert r.status_code == 200
        await _assert_origin_breaker_blocks_missing_origin(c, "consecutive_5xx")


async def test_http_origin_dispute_breaker_blocks_requests_without_origin(tmp_path: Path) -> None:
    async with _client(_breaker_app(tmp_path)) as c:
        locked = await c.post("/v2/escrow/lock", headers=AUTH, json=LOCK)
        assert locked.status_code == 201, locked.text
        eid = locked.json()["escrow_id"]
        r = await c.post(
            f"/v2/escrow/{eid}/audit-and-release", headers=AUTH, json={"status_code": 500, "body_text": "x"}
        )
        assert r.status_code == 200 and r.json()["escrow"]["state"] == "disputed"
        await _assert_origin_breaker_blocks_missing_origin(c, "dispute_audit_failed")


async def test_blank_origin_or_agent_fails_closed_like_omitted() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(max_consecutive_5xx=1, denial_burst_threshold=1))
    switches.report_upstream_outcome(ORIGIN, 500)
    assert switches.check_open("agentB", "   ") is not None
    assert switches.check_open("agentB", OTHER) is None
    switches.reset()
    switches.record_denial("noisy", OTHER, "denylisted")
    assert switches.check_open("", OTHER) is not None
    assert switches.check_open(None, OTHER) is not None
    assert switches.check_open("healthy", OTHER) is None


async def test_http_reset_normalizes_origin_target(tmp_path: Path) -> None:
    async with _client(_breaker_app(tmp_path, GATEKEEPER_BREAKER_MAX_CONSECUTIVE_5XX=1)) as c:
        r = await c.post(
            "/v2/circuit-breaker/report-outcome", headers=AUTH, json={"status_code": 503, "origin": ORIGIN}
        )
        assert [t["target"] for t in r.json()["tripped"]] == [ORIGIN]
        body = {"amount_sompi": 1, "origin": ORIGIN, "agent_id": "agentT"}
        assert (await c.post("/v2/policy/evaluate", headers=AUTH, json=body)).json()["reason"] == "circuit_breaker_open"
        reset = await c.post(
            "/v2/circuit-breaker/reset",
            headers=AUTH,
            json={"target": "HTTPS://API.EXAMPLE.COM:443/", "scope": "origin"},
        )
        assert reset.status_code == 200 and reset.json()["reset"] == 1
        assert (await c.post("/v2/policy/evaluate", headers=AUTH, json=body)).json()["allowed"] is True

        # without an explicit scope, origin-scoped trips are still matched canonically
        await c.post("/v2/circuit-breaker/report-outcome", headers=AUTH, json={"status_code": 503, "origin": ORIGIN})
        reset = await c.post("/v2/circuit-breaker/reset", headers=AUTH, json={"target": "HTTPS://API.EXAMPLE.COM:443/"})
        assert reset.json()["reset"] == 1
        assert (await c.post("/v2/policy/evaluate", headers=AUTH, json=body)).json()["allowed"] is True


def test_reset_target_falls_back_to_exact_string_and_keeps_agent_targets_exact() -> None:
    switches = KillSwitchRegistry(config=BreakerConfig(max_consecutive_5xx=1, denial_burst_threshold=1))
    switches.report_upstream_outcome(ORIGIN, 500)
    assert switches.reset(target="not a url", scope="origin") == 0
    switches.record_denial("AgentX", OTHER, "denylisted")
    assert switches.reset(target="agentx", scope="agent") == 0
    assert switches.reset(target="AgentX", scope="agent") == 1
    assert switches.reset(target=ORIGIN, scope="origin") == 1
