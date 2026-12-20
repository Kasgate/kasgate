"""Explicit, fail-closed kaspa:mainnet support (testnet-10 stays the default)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from gatekeeper.app import ORIGIN_TOKEN_HEADER, GateKeeperApiSettings, create_app
from gatekeeper.config import (
    ConfigError,
    GateKeeperSettings,
    has_network_address_prefix,
    load_settings,
    validate_address_for_network,
)
from gatekeeper.l1_data import L1DataClient, L1DataError
from gatekeeper.wallet import TN10Wallet

TOKEN = "t" * 40
SECRET = "s" * 40
AUTH = {ORIGIN_TOKEN_HEADER: TOKEN}
ORIGIN = "https://api.example.com"
PRIVKEY = "11" * 32

TN10_WALLET = TN10Wallet(private_key_hex=PRIVKEY)
MAINNET_WALLET = TN10Wallet(private_key_hex=PRIVKEY, network="kaspa:mainnet")
TN10_ADDRESS = TN10_WALLET.address
MAINNET_ADDRESS = MAINNET_WALLET.address

ENV_VARS = (
    "KASPA_NETWORK",
    "KASPA_REST_URL",
    "GATEKEEPER_ALLOW_LOCAL_REST_URL",
    "GATEKEEPER_WALLET_ADDRESS",
    "GATEKEEPER_WALLET_PRIVATE_KEY",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _app(tmp_path: Path, **kw: Any) -> Any:
    tmp_path.mkdir(parents=True, exist_ok=True)
    manifest = tmp_path / "policy.json"
    manifest.write_text(json.dumps({"schema_version": "gatekeeper.policy.v2"}))
    settings = GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path,
        GATEKEEPER_ORIGIN_TOKEN=TOKEN,
        GATEKEEPER_CANARY_ENABLED=False,
        GATEKEEPER_POLICY_PATH=manifest,
        GATEKEEPER_V2_DB_PATH=tmp_path / "v2.sqlite",
        GATEKEEPER_DISPUTE_SIGNING_SECRET=SECRET,
        **kw,
    )
    return create_app(settings, auto_wire=False)


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _lock_body(buyer: str, merchant: str, agent: str) -> dict[str, Any]:
    return {
        "amount_sompi": 1000,
        "buyer_address": buyer,
        "merchant_address": merchant,
        "timeout_seconds": 60,
        "origin": ORIGIN,
        "path": "/v1/data",
        "agent_id": agent,
        "audit_policy": {"require_json": True, "required_json_keys": ["ok"]},
    }


# --------------------------------------------------------------------------------------------------------------------
# Settings: network selection and paired REST URL
# --------------------------------------------------------------------------------------------------------------------


def test_default_network_is_testnet10_with_tn10_rest_url() -> None:
    settings = load_settings()
    assert settings.kaspa_network == "kaspa:testnet-10"
    assert settings.kaspa_rest_url == "https://api-tn10.kaspa.org"


def test_mainnet_defaults_to_mainnet_rest_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:mainnet")
    settings = load_settings()
    assert settings.kaspa_network == "kaspa:mainnet"
    assert settings.kaspa_rest_url == "https://api.kaspa.org"
    explicit = GateKeeperSettings(KASPA_NETWORK="kaspa:mainnet", KASPA_REST_URL="https://api.kaspa.org")
    assert explicit.kaspa_rest_url == "https://api.kaspa.org"


@pytest.mark.parametrize(
    ("network", "rest_url"),
    [
        ("kaspa:mainnet", "https://api-tn10.kaspa.org"),
        ("kaspa:testnet-10", "https://api.kaspa.org"),
        ("kaspa:mainnet", "http://api.kaspa.org"),
        ("kaspa:mainnet", "https://api.kaspa.org."),
        ("kaspa:mainnet", "https://evil.example.com"),
    ],
)
def test_cross_network_rest_url_fails_closed(monkeypatch: pytest.MonkeyPatch, network: str, rest_url: str) -> None:
    monkeypatch.setenv("KASPA_NETWORK", network)
    monkeypatch.setenv("KASPA_REST_URL", rest_url)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()


@pytest.mark.parametrize("bad", ["mainnet", "kaspa:testnet-11", "kaspa:testnet", "KASPA:MAINNET", " kaspa:mainnet", ""])
def test_unknown_network_fails_closed(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("KASPA_NETWORK", bad)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()
    with pytest.raises(ConfigError):
        create_app(auto_wire=False, network=bad)


def test_local_rest_url_opt_in_preserved_on_both_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_REST_URL", "http://127.0.0.1:18080")
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()
    monkeypatch.setenv("GATEKEEPER_ALLOW_LOCAL_REST_URL", "true")
    assert load_settings().kaspa_rest_url == "http://127.0.0.1:18080"
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:mainnet")
    settings = load_settings()
    assert settings.kaspa_rest_url == "http://127.0.0.1:18080" and settings.kaspa_network == "kaspa:mainnet"


# --------------------------------------------------------------------------------------------------------------------
# Addresses
# --------------------------------------------------------------------------------------------------------------------


def test_wallet_addresses_are_network_paired() -> None:
    assert TN10_ADDRESS.startswith("kaspatest:")
    assert MAINNET_ADDRESS.startswith("kaspa:") and not MAINNET_ADDRESS.startswith("kaspatest:")
    assert MAINNET_WALLET.network == "kaspa:mainnet" and TN10_WALLET.network == "kaspa:testnet-10"
    assert validate_address_for_network(MAINNET_ADDRESS, "kaspa:mainnet") == MAINNET_ADDRESS
    assert validate_address_for_network(TN10_ADDRESS, "kaspa:testnet-10") == TN10_ADDRESS
    for bad, network in ((TN10_ADDRESS, "kaspa:mainnet"), (MAINNET_ADDRESS, "kaspa:testnet-10")):
        with pytest.raises(ConfigError):
            validate_address_for_network(bad, network)
        with pytest.raises(ConfigError):
            TN10Wallet(address=bad, network=network)
    assert has_network_address_prefix("kaspa:merchant", "kaspa:mainnet")
    assert not has_network_address_prefix("kaspatest:merchant", "kaspa:mainnet")
    assert not has_network_address_prefix("kaspa:merchant", "kaspa:testnet-10")


def test_config_wallet_address_is_network_paired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEKEEPER_WALLET_ADDRESS", MAINNET_ADDRESS)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:mainnet")
    settings = load_settings()
    assert settings.wallet_address == MAINNET_ADDRESS
    assert TN10Wallet.from_settings(settings).address == MAINNET_ADDRESS
    monkeypatch.setenv("GATEKEEPER_WALLET_ADDRESS", TN10_ADDRESS)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()
    monkeypatch.setenv("GATEKEEPER_WALLET_ADDRESS", "")
    monkeypatch.setenv("GATEKEEPER_WALLET_PRIVATE_KEY", PRIVKEY)
    derived = TN10Wallet.from_settings(load_settings())
    assert derived.address == MAINNET_ADDRESS and derived.can_sign


async def test_l1_client_pairs_rest_host_network_check_and_addresses() -> None:
    def handler_for(name: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/info/blockdag":
                return httpx.Response(
                    200,
                    json={
                        "networkName": name,
                        "virtualDaaScore": "1",
                        "blockCount": "1",
                        "headerCount": "1",
                        "difficulty": 1.0,
                    },
                )
            if request.url.path == "/info/virtual-chain-blue-score":
                return httpx.Response(200, json={"blueScore": "1"})
            return httpx.Response(200, json={"mempoolSize": "0", "isSynced": True, "serverVersion": "x"})

        return httpx.MockTransport(handler)

    with pytest.raises(ConfigError):
        L1DataClient("https://api.kaspa.org")
    with pytest.raises(ConfigError):
        L1DataClient("https://api-tn10.kaspa.org", network="kaspa:mainnet")
    with pytest.raises(ConfigError):
        L1DataClient(network="kaspa:testnet-11")

    mainnet = L1DataClient("https://api.kaspa.org", network="kaspa:mainnet", transport=handler_for("kaspa-mainnet"))
    status = await mainnet.get_network_status()
    assert status.network == "kaspa:mainnet"
    await mainnet.aclose()

    wrong = L1DataClient("https://api.kaspa.org", network="kaspa:mainnet", transport=handler_for("kaspa-testnet-10"))
    with pytest.raises(L1DataError):
        await wrong.get_network_status()
    with pytest.raises(ConfigError):
        await wrong.get_address_summary(TN10_ADDRESS)
    await wrong.aclose()

    tn10 = L1DataClient(transport=handler_for("kaspa-mainnet"))
    with pytest.raises(L1DataError, match="non-testnet-10"):
        await tn10.get_network_status()
    with pytest.raises(ConfigError):
        await tn10.get_address_summary(MAINNET_ADDRESS)
    await tn10.aclose()


# --------------------------------------------------------------------------------------------------------------------
# HTTP: /healthz and v2 endpoints
# --------------------------------------------------------------------------------------------------------------------


async def test_healthz_reports_active_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client(create_app(auto_wire=False)) as c:
        assert (await c.get("/healthz")).json()["network"] == "kaspa:testnet-10"
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:mainnet")
    async with _client(create_app(auto_wire=False)) as c:
        assert (await c.get("/healthz")).json() == {
            "status": "ok",
            "service": "kasgate-gatekeeper",
            "network": "kaspa:mainnet",
        }
    async with _client(_app(tmp_path)) as c:
        feed = await c.get("/v1/gatekeeper/health", headers=AUTH)
        assert feed.status_code == 200 and feed.json()["network"] == "kaspa:mainnet"
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:testnet-11")
    with pytest.raises(ConfigError):
        create_app(auto_wire=False)


@pytest.mark.parametrize(
    ("network", "good", "cross"),
    [
        ("kaspa:mainnet", MAINNET_ADDRESS, TN10_ADDRESS),
        ("kaspa:testnet-10", TN10_ADDRESS, MAINNET_ADDRESS),
    ],
)
async def test_cross_network_addresses_fail_closed_on_v2(tmp_path: Path, network: str, good: str, cross: str) -> None:
    app = create_app(_app(tmp_path).state.gatekeeper.settings, auto_wire=False, network=network)
    async with _client(app) as c:
        for field in ("challenge_recipient", "expected_recipient"):
            r = await c.post(
                "/v2/policy/evaluate",
                json={"amount_sompi": 10, "origin": ORIGIN, "agent_id": "agentX", "reserve": True, field: cross},
                headers=AUTH,
            )
            assert r.status_code == 403 and r.json()["error"] == "network_address_mismatch", r.text
        ok = await c.post(
            "/v2/policy/evaluate",
            json={
                "amount_sompi": 10,
                "origin": ORIGIN,
                "agent_id": "agentX",
                "challenge_recipient": good,
                "expected_recipient": good,
            },
            headers=AUTH,
        )
        assert ok.status_code == 200 and ok.json()["allowed"] is True, ok.text
        for buyer, merchant in ((cross, good), (good, cross), (cross, cross)):
            r = await c.post("/v2/escrow/lock", json=_lock_body(buyer, merchant, "agentY"), headers=AUTH)
            assert r.status_code == 422 and r.json()["error"] == "network_address_mismatch", r.text
        assert (await c.get("/v2/escrow", headers=AUTH)).json()["count"] == 0
        r = await c.post("/v2/escrow/lock", json=_lock_body(good, good, "agentY"), headers=AUTH)
        assert r.status_code == 201, r.text


async def test_mainnet_end_to_end_evaluate_lock_and_audited_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:mainnet")
    app = _app(tmp_path)
    assert app.state.gatekeeper.network == "kaspa:mainnet"
    assert app.state.gatekeeper.escrow.network == "kaspa:mainnet"
    async with _client(app) as c:
        assert (await c.get("/healthz")).json()["network"] == "kaspa:mainnet"
        ev = await c.post(
            "/v2/policy/evaluate",
            json={
                "amount_sompi": 1000,
                "origin": ORIGIN,
                "path": "/v1/data",
                "agent_id": "agentM",
                "challenge_recipient": MAINNET_ADDRESS,
                "expected_recipient": MAINNET_ADDRESS,
                "reserve": True,
            },
            headers=AUTH,
        )
        assert ev.status_code == 200 and ev.json()["allowed"] is True and ev.json()["reservation_id"], ev.text
        r = await c.post("/v2/escrow/lock", json=_lock_body(MAINNET_ADDRESS, MAINNET_ADDRESS, "agentM"), headers=AUTH)
        assert r.status_code == 201, r.text
        rec = r.json()
        assert rec["state"] == "locked" and rec["merchant_address"] == MAINNET_ADDRESS
        eid = rec["escrow_id"]
        r = await c.post(
            f"/v2/escrow/{eid}/audit-and-release",
            json={"status_code": 200, "body_text": '{"ok":true}', "latency_ms": 15},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["escrow"]["state"] == "released" and body["audit_result"]["passed"] and body["dispute"] is None
        listed = (await c.get("/v2/escrow", params={"state": "released"}, headers=AUTH)).json()
        assert listed["count"] == 1


async def test_l1_address_route_is_network_paired(tmp_path: Path) -> None:
    from gatekeeper.app import _check_address

    assert _check_address(MAINNET_ADDRESS, "kaspa:mainnet") == MAINNET_ADDRESS
    assert _check_address(TN10_ADDRESS) == TN10_ADDRESS
    for addr, network, code in (
        (TN10_ADDRESS, "kaspa:mainnet", "testnet_address_forbidden"),
        (MAINNET_ADDRESS, "kaspa:testnet-10", "mainnet_address_forbidden"),
    ):
        with pytest.raises(Exception) as info:
            _check_address(addr, network)
        assert getattr(info.value, "code", None) == code
