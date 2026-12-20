"""GateKeeper v2 Phase 1 (GK-2.1) Section 5 CI verification gates."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.policy import (
    GateKeeperPolicy,
    PolicyError,
    canonical_origin,
    load_policy_file,
    load_policy_from_env,
    normalize_route,
    parse_policy,
)
from gatekeeper.policy_engine import (
    EvaluationRequest,
    InMemorySpendLedger,
    LedgerEntry,
    PolicyEngine,
    ReservationNotFoundError,
)
from gatekeeper.session_keys import SessionKeyStore

TOKEN = "t" * 40
NOW = 1_800_000_000.0
ORIGIN = "https://api.example.com"


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def policy(**overrides: Any) -> GateKeeperPolicy:
    data: dict[str, Any] = {"schema_version": "gatekeeper.policy.v2"}
    data.update(overrides)
    return parse_policy(data)


def req(amount: int = 100, **kw: Any) -> EvaluationRequest:
    kw.setdefault("origin", ORIGIN)
    kw.setdefault("path", "/v1/data")
    return EvaluationRequest(amount_sompi=amount, **kw)


def quote(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"kas_usd_price": "0.10", "quoted_at": NOW}
    base.update(kw)
    return base


# --------------------------------------------------------------------------------------------------------------------
# Policy manifest
# --------------------------------------------------------------------------------------------------------------------


def test_policy_hash_is_deterministic_and_order_independent() -> None:
    a = parse_policy('{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":10,"max_hourly_sompi":5}')
    b = parse_policy('{"max_hourly_sompi":5,"schema_version":"gatekeeper.policy.v2","max_daily_sompi":10}')
    assert a.policy_hash == b.policy_hash
    assert a.policy_hash.startswith("sha256:") and len(a.policy_hash) == 71
    assert a.policy_hash != parse_policy('{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":11}').policy_hash


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        "[]",
        '"string"',
        '{"schema_version":"gatekeeper.policy.v1"}',
        '{"max_daily_sompi":1}',
        '{"schema_version":"gatekeeper.policy.v2","unknown":1}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":-1}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":1.5}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":"10"}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":true}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":null,"max_deviation_bps":-1}',
        '{"schema_version":"gatekeeper.policy.v2","max_deviation_bps":10001}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_usd":-1}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_usd":true}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_usd":"1.0000001"}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_usd":"abc"}',
        '{"schema_version":"gatekeeper.policy.v2","allowlist_only":"yes"}',
        '{"schema_version":"gatekeeper.policy.v2","max_quote_age_sec":0}',
        '{"schema_version":"gatekeeper.policy.v2","allowlist":[{"origin":"ftp://example.com"}]}',
        '{"schema_version":"gatekeeper.policy.v2","allowlist":[{"origin":"https://example.com/path"}]}',
        '{"schema_version":"gatekeeper.policy.v2","allowlist":[{"origin":"https://user@example.com"}]}',
        '{"schema_version":"gatekeeper.policy.v2","denylist":[{}]}',
        '{"schema_version":"gatekeeper.policy.v2","denylist":[{"route_prefix":"relative"}]}',
        '{"schema_version":"gatekeeper.policy.v2","denylist":[{"route_prefix":"/a/%2e%2e/b"}]}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_sompi":1,"max_daily_sompi":2}',
        '{"schema_version":"gatekeeper.policy.v2","max_daily_usd":NaN}',
    ],
)
def test_malformed_policies_are_rejected(raw: str) -> None:
    with pytest.raises(PolicyError):
        parse_policy(raw)


def test_policy_loader_file_and_env(tmp_path: Path) -> None:
    assert load_policy_from_env({}) is None
    assert load_policy_from_env({"GATEKEEPER_POLICY_PATH": ""}) is None
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2", "max_daily_sompi": 5}))
    loaded = load_policy_from_env({"GATEKEEPER_POLICY_PATH": str(path)})
    assert loaded is not None and loaded.max_daily_sompi == 5
    assert load_policy_file(path).policy_hash == loaded.policy_hash
    with pytest.raises(PolicyError):
        load_policy_file(tmp_path / "missing.json")
    path.write_text("{bad")
    with pytest.raises(PolicyError):
        load_policy_from_env({"GATEKEEPER_POLICY_PATH": str(path)})


def test_canonical_origin_and_route_normalisation() -> None:
    assert canonical_origin("HTTPS://API.Example.COM:443/") == "https://api.example.com"
    assert canonical_origin("http://example.com:80") == "http://example.com"
    assert canonical_origin("https://example.com:8443") == "https://example.com:8443"
    assert normalize_route("/v1/allowed/../denied") == "/v1/denied"
    assert normalize_route("/v1//a/./b/?x=1") == "/v1/a/b"
    assert normalize_route("/v1/%61dmin") == "/v1/admin"
    for bad in ("/v1/allowed/%2e%2e/admin", "/v1/%2E%2E/x", "/a/%2f..", "/a/..%5c", "/%252e%252e/x", "/../x", "rel"):
        with pytest.raises(ValueError):
            normalize_route(bad)


# --------------------------------------------------------------------------------------------------------------------
# Velocity windows and races
# --------------------------------------------------------------------------------------------------------------------


async def test_per_call_cap() -> None:
    engine = PolicyEngine(policy(max_per_call_sompi=100), clock=Clock())
    assert (await engine.evaluate(req(100), reserve=True)).allowed
    denied = await engine.evaluate(req(101), reserve=True)
    assert not denied.allowed and denied.reason == "per_call_sompi_exceeded"


@pytest.mark.parametrize(
    ("window", "seconds"),
    [("hourly", 3600), ("daily", 86_400), ("monthly", 2_592_000)],
)
async def test_concurrent_bursts_never_exceed_sompi_window(window: str, seconds: int) -> None:
    clock = Clock()
    engine = PolicyEngine(policy(**{f"max_{window}_sompi": 1000}), clock=clock)
    results = await asyncio.gather(*[engine.evaluate(req(100), reserve=True) for _ in range(60)])
    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 10
    assert sum(r.amount_sompi or 0 for r in allowed) == 1000
    assert {r.reason for r in results if not r.allowed} == {f"{window}_sompi_exceeded"}
    # releasing frees budget, committing keeps it counted
    await engine.release(allowed[0].reservation_id or "")
    assert (await engine.evaluate(req(100), reserve=True)).allowed
    await engine.commit(allowed[1].reservation_id or "")
    assert not (await engine.evaluate(req(100), reserve=True)).allowed
    with pytest.raises(ReservationNotFoundError):
        await engine.release(allowed[1].reservation_id or "")
    # rolling window expiry
    clock.now += seconds + 1
    assert (await engine.evaluate(req(100), reserve=True)).allowed


@pytest.mark.parametrize("window", ["hourly", "daily", "monthly"])
async def test_concurrent_bursts_never_exceed_usd_window(window: str) -> None:
    # 100_000_000 sompi (1 KAS) at 0.10 USD/KAS = 0.1 USD; cap 1 USD = 10 calls
    engine = PolicyEngine(policy(**{f"max_{window}_usd": "1"}), clock=Clock())
    results = await asyncio.gather(*[engine.evaluate(req(100_000_000, **quote()), reserve=True) for _ in range(40)])
    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 10
    assert all(r.amount_micro_usd == 100_000 for r in allowed)
    assert {r.reason for r in results if not r.allowed} == {f"{window}_usd_exceeded"}


async def test_per_call_usd_cap_uses_exact_decimal_math() -> None:
    engine = PolicyEngine(policy(max_per_call_usd="0.1"), clock=Clock())
    assert (await engine.evaluate(req(100_000_000, **quote()))).allowed
    denied = await engine.evaluate(req(100_000_001, **quote()))
    assert not denied.allowed and denied.reason == "per_call_usd_exceeded"


@pytest.mark.parametrize(
    "q",
    [
        {},
        {"kas_usd_price": "0.10"},
        {"quoted_at": NOW},
        {"kas_usd_price": "0", "quoted_at": NOW},
        {"kas_usd_price": "-1", "quoted_at": NOW},
        {"kas_usd_price": 0.10, "quoted_at": NOW},
        {"kas_usd_price": "abc", "quoted_at": NOW},
        {"kas_usd_price": "0.10", "quoted_at": NOW - 61},
        {"kas_usd_price": "0.10", "quoted_at": "not a time"},
        {"kas_usd_price": "0.10", "quoted_at": "2027-01-01T00:00:00"},
    ],
)
async def test_stale_or_missing_quotes_fail_closed_when_usd_caps_active(q: dict[str, Any]) -> None:
    engine = PolicyEngine(policy(max_daily_usd="10"), clock=Clock())
    decision = await engine.evaluate(req(100, **q), reserve=True)
    assert not decision.allowed and decision.reason == "stale_or_missing_quote"


async def test_fresh_iso_quote_is_accepted() -> None:
    engine = PolicyEngine(policy(max_daily_usd="10"), clock=Clock())
    assert (await engine.evaluate(req(100, kas_usd_price=Decimal("0.10"), quoted_at=NOW - 59))).allowed


async def test_invalid_amounts_denied() -> None:
    engine = PolicyEngine(policy(), clock=Clock())
    for bad in (0, -5, True, 1.5, "100", None):
        decision = await engine.evaluate(EvaluationRequest(amount_sompi=bad, origin=ORIGIN))
        assert not decision.allowed and decision.reason == "invalid_amount"


class BrokenLedger(InMemorySpendLedger):
    def entries_since(self, since: float) -> list[LedgerEntry]:
        raise OSError("ledger down")


class BrokenWriteLedger(InMemorySpendLedger):
    def put(self, entry: LedgerEntry) -> None:
        raise OSError("ledger down")


@pytest.mark.parametrize("ledger_cls", [BrokenLedger, BrokenWriteLedger])
async def test_ledger_outage_fails_closed(ledger_cls: type[InMemorySpendLedger]) -> None:
    engine = PolicyEngine(policy(max_daily_sompi=1000), ledger=ledger_cls(), clock=Clock())
    decision = await engine.evaluate(req(100), reserve=True)
    assert not decision.allowed and decision.reason == "ledger_unavailable"


# --------------------------------------------------------------------------------------------------------------------
# Allowlists / denylists
# --------------------------------------------------------------------------------------------------------------------


async def test_allowlist_only_and_denylist_precedence_with_traversal() -> None:
    engine = PolicyEngine(
        policy(
            allowlist_only=True,
            allowlist=[{"origin": "HTTPS://API.Example.com:443", "route_prefix": "/v1/allowed"}],
            denylist=[{"route_prefix": "/v1/allowed/admin"}, {"merchant_id": "m-bad"}],
        ),
        clock=Clock(),
    )
    assert (await engine.evaluate(req(path="/v1/allowed/data"))).allowed
    assert (await engine.evaluate(req(origin="https://api.example.com:443/", path="/v1/allowed"))).allowed
    for path in ("/v1/allowed/../admin", "/v1/other", "/v1/allowedx"):
        decision = await engine.evaluate(req(path=path))
        assert not decision.allowed and decision.reason == "not_allowlisted", path
    for path in ("/v1/allowed/%2e%2e/admin", "/v1/allowed/%2E%2E/admin", "/v1/allowed/..%2fadmin"):
        decision = await engine.evaluate(req(path=path))
        assert not decision.allowed and decision.reason == "invalid_route", path
    denied = await engine.evaluate(req(path="/v1/allowed/admin/keys"))
    assert not denied.allowed and denied.reason == "denylisted"
    denied = await engine.evaluate(req(path="/v1/allowed/x", merchant_id="m-bad"))
    assert not denied.allowed and denied.reason == "denylisted"
    denied = await engine.evaluate(req(origin="https://evil.example.com", path="/v1/allowed"))
    assert not denied.allowed and denied.reason == "not_allowlisted"
    denied = await engine.evaluate(req(origin="https://api.example.com/evil", path="/v1/allowed"))
    assert not denied.allowed and decision.reason != "" and denied.reason == "invalid_origin"


async def test_denylist_applies_without_allowlist_only() -> None:
    engine = PolicyEngine(policy(denylist=[{"merchant_id": "m-bad"}]), clock=Clock())
    assert (await engine.evaluate(req(merchant_id="m-ok"))).allowed
    assert (await engine.evaluate(req(merchant_id="m-bad"))).reason == "denylisted"


# --------------------------------------------------------------------------------------------------------------------
# Slippage & manipulation
# --------------------------------------------------------------------------------------------------------------------


async def test_deviation_guardrails() -> None:
    engine = PolicyEngine(policy(max_deviation_bps=150), clock=Clock())
    assert (await engine.evaluate(req(1015, catalog_baseline_sompi=1000))).allowed
    inflated = await engine.evaluate(req(1016, catalog_baseline_sompi=1000))
    assert not inflated.allowed and inflated.reason == "quote_deviation_exceeded"
    assert (await engine.evaluate(req(5000, expected_sompi=1000))).reason == "quote_deviation_exceeded"
    assert (await engine.evaluate(req(900, expected_sompi=1000))).allowed  # cheaper is fine
    assert (await engine.evaluate(req(1, expected_sompi=0))).reason == "quote_deviation_exceeded"
    assert (await engine.evaluate(req(1, expected_sompi=-1))).reason == "invalid_baseline"


async def test_without_deviation_bps_any_increase_over_baseline_is_blocked() -> None:
    engine = PolicyEngine(policy(), clock=Clock())
    assert (await engine.evaluate(req(1001, expected_sompi=1000))).reason == "quote_deviation_exceeded"


async def test_recipient_swap_blocked() -> None:
    engine = PolicyEngine(policy(), clock=Clock())
    ok = await engine.evaluate(req(expected_recipient="kaspatest:qqabc", challenge_recipient="kaspatest:qqabc"))
    assert ok.allowed
    for challenge in ("kaspatest:qqevil", None, ""):
        decision = await engine.evaluate(req(expected_recipient="kaspatest:qqabc", challenge_recipient=challenge))
        assert not decision.allowed and decision.reason == "recipient_mismatch"


async def test_usd_expectation_deviation_and_spoofed_quote() -> None:
    engine = PolicyEngine(policy(max_deviation_bps=150), clock=Clock())
    # 1_000_000 sompi (0.01 KAS) at 0.10 USD/KAS = 0.001 USD
    assert (await engine.evaluate(req(1_000_000, expected_usd="0.001", **quote()))).allowed
    spoofed = await engine.evaluate(req(2_000_000, expected_usd="0.001", **quote()))
    assert not spoofed.allowed and spoofed.reason == "quote_deviation_exceeded"
    stale = await engine.evaluate(req(1_000_000, expected_usd="0.001", kas_usd_price="0.10", quoted_at=NOW - 999))
    assert not stale.allowed and stale.reason == "stale_or_missing_quote"


# --------------------------------------------------------------------------------------------------------------------
# Session keys
# --------------------------------------------------------------------------------------------------------------------


async def _engine_with_key(**key_kw: Any) -> tuple[PolicyEngine, str, Clock]:
    clock = Clock()
    engine = PolicyEngine(policy(max_daily_sompi=10**12), clock=clock)
    params: dict[str, Any] = {
        "policy_hash": engine.policy_hash,
        "agent_id": "agent-1",
        "ttl_seconds": 600,
        "max_cumulative_sompi": 1000,
    }
    params.update(key_kw)
    key = await engine.session_keys.issue(**params)
    return engine, key.session_key_id, clock


async def test_session_key_failures_fail_closed() -> None:
    engine, kid, clock = await _engine_with_key()
    assert (await engine.evaluate(req(10, session_key_id=kid), reserve=True)).allowed
    assert (await engine.evaluate(req(10, session_key_id="gsk_unknown"))).reason == "session_key_unknown"

    other, other_kid, _ = await _engine_with_key(policy_hash="sha256:" + "0" * 64)
    assert (await other.evaluate(req(10, session_key_id=other_kid))).reason == "session_key_policy_mismatch"

    clock.now += 600
    assert (await engine.evaluate(req(10, session_key_id=kid))).reason == "session_key_expired"

    engine2, kid2, _ = await _engine_with_key()
    await engine2.session_keys.revoke(kid2)
    assert (await engine2.evaluate(req(10, session_key_id=kid2), reserve=True)).reason == "session_key_revoked"

    engine3, kid3, _ = await _engine_with_key(allowed_origins=["https://ok.example.com"], allowed_merchants=["m1"])
    assert (await engine3.evaluate(req(10, session_key_id=kid3, merchant_id="m1"))).reason == (
        "session_key_origin_not_allowed"
    )
    ok = await engine3.evaluate(req(10, session_key_id=kid3, origin="https://ok.example.com", merchant_id="m1"))
    assert ok.allowed
    bad_merchant = await engine3.evaluate(
        req(10, session_key_id=kid3, origin="https://ok.example.com", merchant_id="m2")
    )
    assert bad_merchant.reason == "session_key_merchant_not_allowed"


async def test_session_key_cumulative_cap_under_concurrency() -> None:
    engine, kid, _ = await _engine_with_key(max_cumulative_sompi=1000)
    results = await asyncio.gather(*[engine.evaluate(req(100, session_key_id=kid), reserve=True) for _ in range(50)])
    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 10
    assert {r.reason for r in results if not r.allowed} == {"session_key_budget_exceeded"}
    await engine.release(allowed[0].reservation_id or "")
    again = await engine.evaluate(req(100, session_key_id=kid), reserve=True)
    assert again.allowed
    await engine.commit(again.reservation_id or "")
    key = await engine.session_keys.get(kid)
    assert key is not None and key.spent_sompi == 100


async def test_session_key_store_rejects_bad_issue_params() -> None:
    store = SessionKeyStore(clock=Clock())
    with pytest.raises(ValueError):
        await store.issue(policy_hash="sha256:x", agent_id="a", ttl_seconds=0, max_cumulative_sompi=1)
    with pytest.raises(ValueError):
        await store.issue(
            policy_hash="sha256:x", agent_id="a", ttl_seconds=10, max_cumulative_sompi=1, allowed_origins=["nope"]
        )


# --------------------------------------------------------------------------------------------------------------------
# API endpoints
# --------------------------------------------------------------------------------------------------------------------


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _settings(tmp_path: Path) -> GateKeeperApiSettings:
    return GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path, GATEKEEPER_ORIGIN_TOKEN=TOKEN, GATEKEEPER_CANARY_ENABLED=False
    )


AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}


async def test_v2_policy_disabled_when_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GATEKEEPER_POLICY_PATH", raising=False)
    app = create_app(_settings(tmp_path), canary_enabled=False, auto_wire=False)
    async with _client(app) as client:
        assert (await client.get("/v2/policy")).status_code == 401
        response = await client.get("/v2/policy", headers=AUTH)
        assert response.status_code == 200 and response.json() == {"enabled": False}
        evaluated = await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 5})
        assert evaluated.status_code == 200 and evaluated.json()["allowed"] is False
        assert (await client.get("/v2/session-keys", headers=AUTH)).status_code == 503
        assert (await client.get("/healthz")).status_code == 200


async def test_v2_policy_loaded_from_env_and_invalid_policy_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2", "max_per_call_sompi": 50}))
    monkeypatch.setenv("GATEKEEPER_POLICY_PATH", str(path))
    app = create_app(_settings(tmp_path), canary_enabled=False, auto_wire=False)
    async with _client(app) as client:
        body = (await client.get("/v2/policy", headers=AUTH)).json()
        assert body["enabled"] is True and body["policy_hash"] == parse_policy(path.read_text()).policy_hash
        assert (await client.get("/_gatekeeper/v2/policy", headers=AUTH)).json()["enabled"] is True
    path.write_text("{broken")
    app = create_app(_settings(tmp_path), canary_enabled=False, auto_wire=False)
    async with _client(app) as client:
        assert (await client.get("/v2/policy", headers=AUTH)).json() == {"enabled": False, "error": "policy_invalid"}
        evaluated = await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 5})
        assert evaluated.json()["allowed"] is False and evaluated.json()["reason"] == "policy_invalid"
        issued = await client.post(
            "/v2/session-keys", headers=AUTH, json={"agent_id": "a", "ttl_seconds": 60, "max_cumulative_sompi": 10}
        )
        assert issued.status_code == 503


async def test_v2_evaluate_and_session_key_lifecycle(tmp_path: Path) -> None:
    engine = PolicyEngine(
        policy(max_per_call_sompi=100, allowlist_only=True, allowlist=[{"origin": ORIGIN}]), clock=Clock()
    )
    app = create_app(_settings(tmp_path), canary_enabled=False, auto_wire=False, policy_engine=engine)
    async with _client(app) as client:
        for method, url in (
            ("POST", "/v2/policy/evaluate"),
            ("POST", "/v2/session-keys"),
            ("GET", "/v2/session-keys"),
            ("POST", "/v2/session-keys/x/revoke"),
        ):
            assert (await client.request(method, url, json={})).status_code == 401
            assert (
                await client.request(method, url, json={}, headers={ORIGIN_TOKEN_HEADER: "wrong" * 8})
            ).status_code == 403

        dry = await client.post(
            "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 50, "origin": ORIGIN, "path": "/v1/x"}
        )
        assert dry.status_code == 200 and dry.json()["allowed"] is True and dry.json()["reservation_id"] is None
        assert dry.json()["policy_hash"] == engine.policy_hash

        issued = await client.post(
            "/v2/session-keys",
            headers=AUTH,
            json={"agent_id": "agent-1", "ttl_seconds": 600, "max_cumulative_sompi": 80, "allowed_origins": [ORIGIN]},
        )
        assert issued.status_code == 201
        kid = issued.json()["session_key_id"]
        assert issued.json()["policy_hash"] == engine.policy_hash

        bad = await client.post(
            "/v2/session-keys",
            headers=AUTH,
            json={"agent_id": "a", "ttl_seconds": 60, "max_cumulative_sompi": 1, "x": 1},
        )
        assert bad.status_code == 422

        reserved = await client.post(
            "/v2/policy/evaluate",
            headers=AUTH,
            json={"amount_sompi": 50, "origin": ORIGIN, "session_key_id": kid, "reserve": True},
        )
        assert reserved.json()["reason"] == "reserved"
        rid = reserved.json()["reservation_id"]
        over = await client.post(
            "/v2/policy/evaluate",
            headers=AUTH,
            json={"amount_sompi": 50, "origin": ORIGIN, "session_key_id": kid, "reserve": True},
        )
        assert over.json()["allowed"] is False and over.json()["reason"] == "session_key_budget_exceeded"
        listed = (await client.get("/v2/session-keys", headers=AUTH)).json()["session_keys"]
        assert listed[0]["reserved_sompi"] == 50

        committed = await client.post("/v2/policy/commit", headers=AUTH, json={"reservation_id": rid})
        assert committed.status_code == 200 and committed.json()["status"] == "committed"
        assert (await client.post("/v2/policy/release", headers=AUTH, json={"reservation_id": rid})).status_code == 404

        blocked = await client.post(
            "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 10, "origin": "https://other.example.com"}
        )
        assert blocked.json()["reason"] == "not_allowlisted"
        assert (await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": -1})).status_code == 422
        assert (await client.post("/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 1.5})).status_code == 422

        revoked = await client.post(f"/v2/session-keys/{kid}/revoke", headers=AUTH)
        assert revoked.status_code == 200 and revoked.json()["revoked"] is True
        after = await client.post(
            "/v2/policy/evaluate", headers=AUTH, json={"amount_sompi": 10, "origin": ORIGIN, "session_key_id": kid}
        )
        assert after.json()["reason"] == "session_key_revoked"
        assert (await client.post("/v2/session-keys/gsk_missing/revoke", headers=AUTH)).status_code == 404
