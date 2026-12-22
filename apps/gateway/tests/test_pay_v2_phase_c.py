"""KasGate Pay v2 Phase C: Non-custodial Fiat-to-KAS On-Ramp & Merchant Off-Ramp Partner Hooks."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import config as config_module
from app import pay_phase_c
from app.config import get_settings
from app.models import MerchantOfframpConfig, Webhook
from app.pay_checkout import PaySession, session_key
from app.pay_orders import EVENT_KAS_CONFIRMED, EVENT_STABLECOIN_SETTLED, enqueue_pay_events
from app.pay_phase_c import (
    drain_offramp_tasks,
    set_offramp_dispatch_client,
)
from app.schemas import (
    WEBHOOK_EVENT_TYPE_HEADER,
    WEBHOOK_NETWORK_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    validate_webhook_url,
)
from app.webhooks import encrypt_secret, generate_webhook_secret, verify_signature
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, bearer, seed_endpoint
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401


async def _merchant(maker: async_sessionmaker[AsyncSession], slug: str) -> tuple[uuid.UUID, dict[str, str]]:
    seed = await seed_endpoint(maker, slug=slug, address=MERCHANT_ADDRESS)
    return seed.merchant_id, bearer(seed.api_key)


async def _seed_webhook(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> str:
    secret = generate_webhook_secret()
    async with maker() as db:
        db.add(
            Webhook(
                merchant_id=merchant_id,
                url="https://hooks.example.com/main",
                secret_encrypted=encrypt_secret(secret),
                secret_prefix=secret[:10],
                event_types=["settlement.completed"],
                is_active=True,
            )
        )
        await db.commit()
    return secret


async def _store_session(
    pay: PayHarness,
    *,
    merchant_id: str,
    status: str = "pending",
    settlement_asset: str = "KAS",
    settlement_address: str = MERCHANT_ADDRESS,
    deposit_address: str | None = None,
    quoted_sompi: int = 125_000_000,
    amount_usd: str = "10.00",
    expires_delta: timedelta = timedelta(minutes=15),
    underpaid_amount_sompi: int = 0,
) -> PaySession:
    now = datetime.now(UTC)
    sid = f"pay_{uuid.uuid4().hex}"
    session = PaySession(
        session_id=sid,
        status=status,  # type: ignore[arg-type]
        network="kaspa:testnet-10",
        merchant_id=merchant_id,
        merchant_authenticated=True,
        item_name="Coffee",
        sku=None,
        origin_url=None,
        amount_usd=amount_usd,
        quoted_sompi=quoted_sompi,
        kas_usd_rate="0.080000",
        kas_usd_rate_source="oracle",
        settlement_asset=settlement_asset,
        settlement_chain="kaspa" if settlement_asset == "KAS" else "base",
        settlement_address=settlement_address,
        rail="kaspa:testnet-10" if settlement_asset == "KAS" else "base:usdc",
        deposit_address=deposit_address or settlement_address,
        demo=False,
        created_at=now.isoformat(),
        created_at_daa=12345,
        expires_at=(now + expires_delta).isoformat(),
        underpaid_amount_sompi=underpaid_amount_sompi,
    )
    await pay.redis.set(session_key(sid), session.model_dump_json(), ex=3600)
    return session


def _patch_onramp_env(monkeypatch: pytest.MonkeyPatch, *, provider: str | None, widget_url: str | None) -> None:
    if provider is None:
        monkeypatch.delenv("KASGATE_ONRAMP_PROVIDER", raising=False)
    else:
        monkeypatch.setenv("KASGATE_ONRAMP_PROVIDER", provider)
    if widget_url is None:
        monkeypatch.delenv("KASGATE_ONRAMP_WIDGET_URL", raising=False)
    else:
        monkeypatch.setenv("KASGATE_ONRAMP_WIDGET_URL", widget_url)
    config_module.get_settings.cache_clear()


# ---------------------------------------------------------------- Non-custodial Fiat-to-KAS On-Ramp


async def test_onramp_missing_or_invalid_session_returns_404(pay: PayHarness) -> None:
    r_bad = await pay.client.post("/v1/pay/sessions/not-a-valid-id/onramp")
    assert r_bad.status_code == 404
    r_missing = await pay.client.post(f"/v1/pay/sessions/pay_{'0' * 32}/onramp")
    assert r_missing.status_code == 404


async def test_onramp_single_output_kas_configured_and_unconfigured(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, _ = await _merchant(sessionmaker, "onramp-kas")
    session = await _store_session(
        pay,
        merchant_id=str(mid),
        quoted_sompi=125_500_000,
        amount_usd="10.04",
    )

    try:
        # Unconfigured -> enabled=false, reason=onramp_not_configured
        _patch_onramp_env(monkeypatch, provider=None, widget_url=None)
        res_unconf = await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")
        assert res_unconf.status_code == 200
        assert res_unconf.headers.get("cache-control") == "no-store"
        body = res_unconf.json()
        assert body["enabled"] is False
        assert body["reason"] == "onramp_not_configured"
        assert body["provider"] is None
        assert body["widget_url"] is None
        assert body["destination_address"] is None
        assert body["amount_kas"] is None
        assert body["amount_usd"] == "10.04"
        assert body["expires_at"] == session.expires_at

        # Configured with valid public HTTPS URL -> enabled=true with exact sompi->KAS math
        _patch_onramp_env(monkeypatch, provider="moonpay", widget_url="https://buy.moonpay.com/?currencyCode=kas")
        res_ok = await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")
        assert res_ok.status_code == 200
        assert res_ok.headers.get("cache-control") == "no-store"
        ok_body = res_ok.json()
        assert ok_body["enabled"] is True
        assert ok_body["provider"] == "moonpay"
        assert ok_body["destination_address"] == MERCHANT_ADDRESS
        assert ok_body["amount_kas"] == "1.255"
        assert ok_body["amount_usd"] == "10.04"
        assert ok_body["expires_at"] == session.expires_at

        parsed = urlsplit(ok_body["widget_url"])
        assert parsed.scheme == "https"
        assert parsed.netloc == "buy.moonpay.com"
        qs = parse_qs(parsed.query)
        assert qs["currencyCode"] == ["kas"]
        assert qs["destination_address"] == [MERCHANT_ADDRESS]
        assert qs["amount_kas"] == ["1.255"]
        assert qs["amount_usd"] == ["10.04"]
    finally:
        _patch_onramp_env(monkeypatch, provider=None, widget_url=None)


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://buy.moonpay.com/widget",
        "https://127.0.0.1/widget",
        "https://localhost/widget",
        "https://10.0.0.5/widget",
        "https://169.254.169.254/latest",
        "https://user:secret@buy.moonpay.com/widget",
        "https://buy.moonpay.com/widget#frag",
    ],
)
async def test_onramp_refuses_unsafe_widget_url_config(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    unsafe_url: str,
) -> None:
    mid, _ = await _merchant(sessionmaker, f"onramp-unsafe-{uuid.uuid4().hex[:6]}")
    session = await _store_session(pay, merchant_id=str(mid))
    try:
        _patch_onramp_env(monkeypatch, provider="moonpay", widget_url=unsafe_url)
        res = await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")
        assert res.status_code == 200
        body = res.json()
        assert body["enabled"] is False
        assert body["widget_url"] is None
        assert body["reason"] == "onramp_not_configured"
    finally:
        _patch_onramp_env(monkeypatch, provider=None, widget_url=None)


async def test_onramp_rejects_multi_output_and_non_payable_sessions(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, _ = await _merchant(sessionmaker, "onramp-elig")
    try:
        _patch_onramp_env(monkeypatch, provider="moonpay", widget_url="https://buy.moonpay.com/")

        # Stablecoin / non-KAS session -> multi_output_not_supported
        usdc = await _store_session(pay, merchant_id=str(mid), settlement_asset="USDC")
        r_usdc = await pay.client.post(f"/v1/pay/sessions/{usdc.session_id}/onramp")
        assert r_usdc.status_code == 200
        assert r_usdc.json()["enabled"] is False
        assert r_usdc.json()["reason"] == "multi_output_not_supported"

        # Non-direct deposit address (e.g. treasury/vault) -> multi_output_not_supported
        indirect = await _store_session(
            pay,
            merchant_id=str(mid),
            settlement_asset="KAS",
            settlement_address=MERCHANT_ADDRESS,
            deposit_address="kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
        )
        r_ind = await pay.client.post(f"/v1/pay/sessions/{indirect.session_id}/onramp")
        assert r_ind.status_code == 200
        assert r_ind.json()["reason"] == "multi_output_not_supported"

        # Expired session -> session_not_payable
        expired = await _store_session(pay, merchant_id=str(mid), expires_delta=timedelta(minutes=-5))
        r_exp = await pay.client.post(f"/v1/pay/sessions/{expired.session_id}/onramp")
        assert r_exp.status_code == 200
        assert r_exp.json()["enabled"] is False
        assert r_exp.json()["reason"] == "session_not_payable"

        # Settled session -> session_not_payable
        settled = await _store_session(pay, merchant_id=str(mid), status="settled")
        r_set = await pay.client.post(f"/v1/pay/sessions/{settled.session_id}/onramp")
        assert r_set.status_code == 200
        assert r_set.json()["reason"] == "session_not_payable"

        # Underpaid session -> session_not_payable
        underpaid = await _store_session(pay, merchant_id=str(mid), underpaid_amount_sompi=1000)
        r_und = await pay.client.post(f"/v1/pay/sessions/{underpaid.session_id}/onramp")
        assert r_und.status_code == 200
        assert r_und.json()["reason"] == "session_not_payable"
    finally:
        _patch_onramp_env(monkeypatch, provider=None, widget_url=None)


async def test_onramp_ip_rate_limit(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, _ = await _merchant(sessionmaker, "onramp-rl")
    session = await _store_session(pay, merchant_id=str(mid))
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RL_UNPAID_PROXY_PER_MINUTE", "2")
    config_module.get_settings.cache_clear()
    try:
        assert (await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")).status_code == 200
        assert (await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")).status_code == 200
        blocked = await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")
        assert blocked.status_code == 429
        assert blocked.json()["error"] == "rate_limited"
    finally:
        monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
        monkeypatch.delenv("RL_UNPAID_PROXY_PER_MINUTE", raising=False)
        config_module.get_settings.cache_clear()


# ---------------------------------------------------------------- Off-Ramp CRUD & Validation


async def test_offramp_get_defaults_and_put_roundtrip(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    # Unauthenticated -> 401
    assert (await pay.client.get("/v1/pay/offramp")).status_code == 401
    assert (await pay.client.put("/v1/pay/offramp", json={"enabled": False})).status_code == 401

    mid, auth = await _merchant(sessionmaker, "offramp-crud")
    await _seed_webhook(sessionmaker, mid)

    # Default GET
    res_get = await pay.client.get("/v1/pay/offramp", headers=auth)
    assert res_get.status_code == 200
    assert res_get.headers.get("cache-control") == "no-store"
    data = res_get.json()
    assert data["config"]["enabled"] is False
    assert data["config"]["provider"] is None
    assert data["config"]["webhook_url"] is None
    assert data["config"]["auto_trigger_events"] == ["settlement.completed"]
    assert data["config"]["min_usd"] is None
    assert data["config"]["partner_portal_url"] is None
    assert len(data["partners"]) >= 3
    for partner in data["partners"]:
        assert validate_webhook_url(partner["portal_url"]).startswith("https://")
        assert partner["url"] == partner["portal_url"]
        assert partner["id"] and partner["name"] and partner["supported_assets"]

    # PUT with provider + webhook_url + min_usd
    put_payload = {
        "enabled": True,
        "provider": "moonpay",
        "webhook_url": "https://hooks.example.com/offramp",
        "auto_trigger_events": ["payment.confirmed", "settlement.completed"],
        "min_usd": "25.50",
    }
    res_put = await pay.client.put("/v1/pay/offramp", json=put_payload, headers=auth)
    assert res_put.status_code == 200, res_put.text
    saved = res_put.json()
    assert saved["config"]["enabled"] is True
    assert saved["config"]["provider"] == "moonpay"
    assert saved["partner_id"] == "moonpay"
    assert saved["config"]["webhook_url"] == "https://hooks.example.com/offramp"
    assert saved["config"]["auto_trigger_events"] == ["payment.confirmed", "settlement.completed"]
    assert saved["config"]["min_usd"] == "25.50"
    assert saved["config"]["partner_portal_url"] == "https://www.moonpay.com/sell"

    # Also accepts partner_id alias from web client
    res_alias = await pay.client.put(
        "/v1/pay/offramp",
        json={
            "enabled": True,
            "partner_id": "transak",
            "webhook_url": "https://hooks.example.com/offramp-2",
            "auto_trigger_events": ["settlement.completed"],
            "min_usd": 100,
        },
        headers=auth,
    )
    assert res_alias.status_code == 200, res_alias.text
    assert res_alias.json()["config"]["provider"] == "transak"
    assert res_alias.json()["config"]["min_usd"] == "100.00"

    # Verify DB row
    async with sessionmaker() as db:
        row = await db.get(MerchantOfframpConfig, mid)
        assert row is not None
        assert row.enabled is True
        assert row.provider == "transak"
        assert row.min_usd == Decimal("100.00")


@pytest.mark.parametrize(
    "bad_payload",
    [
        # extra="forbid"
        {"enabled": False, "unknown_field": "nope"},
        # SSRF / unsafe URLs
        {"enabled": True, "webhook_url": "http://hooks.example.com/x"},
        {"enabled": True, "webhook_url": "https://localhost/hook"},
        {"enabled": True, "webhook_url": "https://127.0.0.1/hook"},
        {"enabled": True, "webhook_url": "https://10.0.0.1/hook"},
        {"enabled": True, "webhook_url": "https://169.254.169.254/latest"},
        {"enabled": True, "webhook_url": "https://[::1]/hook"},
        {"enabled": True, "webhook_url": "https://user:pass@hooks.example.com/x"},
        {"enabled": True, "webhook_url": "https://hooks.example.com/x#frag"},
        # enabled=true without webhook_url
        {"enabled": True, "webhook_url": None},
        # bool / negative / invalid min_usd
        {"enabled": False, "min_usd": True},
        {"enabled": False, "min_usd": False},
        {"enabled": False, "min_usd": -1},
        {"enabled": False, "min_usd": "-0.01"},
        {"enabled": False, "min_usd": "1.234"},
        {"enabled": False, "min_usd": "not-a-number"},
        # invalid events / duplicates / empty when enabled
        {"enabled": False, "auto_trigger_events": ["payment.expired"]},
        {"enabled": False, "auto_trigger_events": ["payment.confirmed", "payment.confirmed"]},
        {"enabled": True, "webhook_url": "https://hooks.example.com/x", "auto_trigger_events": []},
        # unknown provider or mismatched provider/partner_id
        {"enabled": False, "provider": "nonexistent"},
        {"enabled": False, "provider": "moonpay", "partner_id": "transak"},
        # non-bool enabled
        {"enabled": "yes"},
    ],
)
async def test_offramp_put_strict_validation(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    bad_payload: dict[str, Any],
) -> None:
    _, auth = await _merchant(sessionmaker, f"offramp-bad-{uuid.uuid4().hex[:6]}")
    res = await pay.client.put("/v1/pay/offramp", json=bad_payload, headers=auth)
    assert res.status_code == 422, f"expected 422 for {bad_payload}, got {res.status_code}: {res.text}"


# ---------------------------------------------------------------- POS Staff Token 403 Isolation


async def test_offramp_routes_block_pos_staff_token_with_403(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    mid, auth = await _merchant(sessionmaker, "offramp-pos-403")
    pin_res = await pay.client.post("/v1/pos/pins", json={"label": "Register 1", "pin": "7391"}, headers=auth)
    assert pin_res.status_code == 201
    unlock_res = await pay.client.post("/v1/pos/unlock", json={"merchant_id": str(mid), "pin": "7391"})
    assert unlock_res.status_code == 200
    pos_token = unlock_res.json()["pos_token"]

    for headers in (
        {"Authorization": f"Bearer {pos_token}"},
        {"X-KasGate-POS-Token": pos_token},
    ):
        for method, path, body in (
            ("GET", "/v1/pay/offramp", None),
            ("PUT", "/v1/pay/offramp", {"enabled": False}),
            ("POST", "/v1/pay/offramp/test", {}),
        ):
            resp = await pay.client.request(method, path, json=body, headers=headers)
            assert resp.status_code == 403, f"{method} {path} returned {resp.status_code}: {resp.text}"
            assert resp.json()["error"] == "pos_token_forbidden"


# ---------------------------------------------------------------- Signed offramp.test Delivery


async def test_offramp_test_webhook_signed_redirects_and_rate_limit(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, auth = await _merchant(sessionmaker, "offramp-test")

    # Seed an active merchant webhook secret so we verify signing uses it
    wh_secret = generate_webhook_secret()
    async with sessionmaker() as db:
        db.add(
            Webhook(
                merchant_id=mid,
                url="https://hooks.example.com/main",
                secret_encrypted=encrypt_secret(wh_secret),
                secret_prefix=wh_secret[:10],
                event_types=["settlement.completed"],
                is_active=True,
            )
        )
        await db.commit()

    # Before configuring webhook_url -> 422
    r_missing = await pay.client.post("/v1/pay/offramp/test", headers=auth)
    assert r_missing.status_code == 422

    # Save off-ramp config
    put_res = await pay.client.put(
        "/v1/pay/offramp",
        json={
            "enabled": True,
            "provider": "custom",
            "webhook_url": "https://hooks.example.com/offramp",
            "auto_trigger_events": ["settlement.completed"],
            "min_usd": "10.00",
        },
        headers=auth,
    )
    assert put_res.status_code == 200

    captured: list[httpx.Request] = []
    mode = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if mode["status"] == 302:
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/evil"})
        if mode["status"] == -1:
            raise httpx.ConnectError("SSRF blocked: private IP")
        return httpx.Response(mode["status"], json={"received": True})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    orig_client = pay.app.state.webhook_client
    pay.app.state.webhook_client = mock_client
    try:
        # 1. Successful signed delivery
        r_ok = await pay.client.post("/v1/pay/offramp/test", headers=auth)
        assert r_ok.status_code == 200, r_ok.text
        ok_data = r_ok.json()
        assert ok_data["ok"] is True
        assert ok_data["delivered"] is True
        assert ok_data["status_code"] == 200
        assert ok_data["error"] is None
        assert len(captured) == 1

        req = captured[0]
        assert str(req.url) == "https://hooks.example.com/offramp"
        assert req.headers[WEBHOOK_EVENT_TYPE_HEADER] == "offramp.test"
        sig_header = req.headers[WEBHOOK_SIGNATURE_HEADER]
        net_header = req.headers[WEBHOOK_NETWORK_HEADER]
        assert verify_signature(
            wh_secret,
            sig_header,
            req.content,
            expected_network=get_settings().kaspa_network,
            network_header=net_header,
        )
        envelope = json.loads(req.content)
        assert envelope["type"] == "offramp.test"
        assert envelope["merchant_id"] == str(mid)
        assert envelope["data"]["test"] is True

        # 2. Redirects are NOT followed
        mode["status"] = 302
        r_redir = await pay.client.post("/v1/pay/offramp/test", headers=auth)
        assert r_redir.status_code == 200
        assert r_redir.json()["ok"] is False
        assert r_redir.json()["status_code"] == 302
        assert "redirects" in (r_redir.json()["error"] or "").lower()

        # 3. SSRF / transport failure surfaces cleanly
        mode["status"] = -1
        r_ssrf = await pay.client.post("/v1/pay/offramp/test", headers=auth)
        assert r_ssrf.status_code == 200
        assert r_ssrf.json()["ok"] is False
        assert r_ssrf.json()["status_code"] is None
        assert "SSRF" in (r_ssrf.json()["error"] or "")

        # 4. Rate limit per merchant (clear prior counter from steps 1-3)
        mode["status"] = 200
        await pay.redis.delete(f"kasgate:rl:offramp_test:{mid}")
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
        monkeypatch.setenv("RL_WEBHOOK_TEST_PER_MINUTE", "1")
        config_module.get_settings.cache_clear()
        assert (await pay.client.post("/v1/pay/offramp/test", headers=auth)).status_code == 200
        r_rl = await pay.client.post("/v1/pay/offramp/test", headers=auth)
        assert r_rl.status_code == 429
    finally:
        pay.app.state.webhook_client = orig_client
        await mock_client.aclose()
        monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
        monkeypatch.delenv("RL_WEBHOOK_TEST_PER_MINUTE", raising=False)
        config_module.get_settings.cache_clear()


# ---------------------------------------------------------------- Auto-trigger offramp.settlement_ready


async def test_offramp_auto_trigger_dispatch_and_failure_isolation(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    mid, auth = await _merchant(sessionmaker, "offramp-auto")
    wh_secret = await _seed_webhook(sessionmaker, mid)

    # Configure off-ramp hook: enabled, settlement.completed only, min_usd=25.00
    put_res = await pay.client.put(
        "/v1/pay/offramp",
        json={
            "enabled": True,
            "provider": "moonpay",
            "webhook_url": "https://hooks.example.com/auto",
            "auto_trigger_events": ["settlement.completed"],
            "min_usd": "25.00",
        },
        headers=auth,
    )
    assert put_res.status_code == 200

    captured: list[httpx.Request] = []
    fail_mode = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if fail_mode["fail"]:
            raise httpx.ConnectError("upstream down")
        return httpx.Response(200, json={"ok": True})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    set_offramp_dispatch_client(mock_client)
    try:
        async with sessionmaker() as db:
            secret = wh_secret

            # 1. Below min_usd ($10.00 < $25.00) -> skipped
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_STABLECOIN_SETTLED,
                data={"session_id": "pay_1", "amount_usd": "10.00", "settlement_asset": "USDC"},
                source_id="src_below",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(captured) == 0

        # 2. Event not subscribed (payment.confirmed only via EVENT_KAS_CONFIRMED) -> skipped
        async with sessionmaker() as db:
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_KAS_CONFIRMED,
                data={"session_id": "pay_2", "amount_usd": "50.00", "settlement_asset": "KAS"},
                source_id="src_wrong_event",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(captured) == 0

        # 3. Matching event & amount_usd >= min_usd -> dispatches signed offramp.settlement_ready
        async with sessionmaker() as db:
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_STABLECOIN_SETTLED,
                data={
                    "session_id": "pay_3",
                    "order_id": "ord_3",
                    "amount_usd": "50.00",
                    "settlement_asset": "USDC",
                    "merchant_stablecoin_tx_hash": "0xabc123",
                },
                source_id="src_ok",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(captured) == 1

        req = captured[0]
        assert str(req.url) == "https://hooks.example.com/auto"
        assert req.headers[WEBHOOK_EVENT_TYPE_HEADER] == "offramp.settlement_ready"
        assert verify_signature(
            secret,
            req.headers[WEBHOOK_SIGNATURE_HEADER],
            req.content,
            expected_network=get_settings().kaspa_network,
            network_header=req.headers[WEBHOOK_NETWORK_HEADER],
        )
        body = json.loads(req.content)
        assert body["type"] == "offramp.settlement_ready"
        assert body["data"]["trigger_event"] == "settlement.completed"
        assert body["data"]["amount_usd"] == "50.00"
        assert body["data"]["provider"] == "moonpay"
        assert body["data"]["session_id"] == "pay_3"
        assert body["data"]["txid"] == "0xabc123"
        assert body["data"]["settlement_asset"] == "USDC"

        # 4. Failure isolation: outbound failure never raises or breaks payment confirmation
        fail_mode["fail"] = True
        async with sessionmaker() as db:
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_STABLECOIN_SETTLED,
                data={"session_id": "pay_4", "amount_usd": "75.00", "settlement_asset": "USDC"},
                source_id="src_fail",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(captured) == 2

        # 5. Disabled config -> skipped
        dis_res = await pay.client.put(
            "/v1/pay/offramp",
            json={
                "enabled": False,
                "provider": "moonpay",
                "webhook_url": "https://hooks.example.com/auto",
                "auto_trigger_events": ["settlement.completed"],
                "min_usd": "25.00",
            },
            headers=auth,
        )
        assert dis_res.status_code == 200
        before_count = len(captured)
        async with sessionmaker() as db:
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_STABLECOIN_SETTLED,
                data={"session_id": "pay_5", "amount_usd": "100.00", "settlement_asset": "USDC"},
                source_id="src_disabled",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(captured) == before_count
    finally:
        set_offramp_dispatch_client(None)
        await mock_client.aclose()
        _ = pay_phase_c


_ = pay_phase_c


# ---------------------------------------------------------------- Round 1 QA fixes


async def _enable_offramp(
    pay: PayHarness, auth: dict[str, str], events: list[str] | None = None, min_usd: str = "0"
) -> None:
    res = await pay.client.put(
        "/v1/pay/offramp",
        json={
            "enabled": True,
            "provider": "moonpay",
            "webhook_url": "https://hooks.example.com/auto",
            "auto_trigger_events": events or ["settlement.completed"],
            "min_usd": min_usd,
        },
        headers=auth,
    )
    assert res.status_code == 200, res.text


class _Capture:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle), follow_redirects=False)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"ok": True})


async def test_offramp_requires_active_webhook_signing_secret(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "offramp-nosecret")
    enable = {
        "enabled": True,
        "provider": "custom",
        "webhook_url": "https://hooks.example.com/offramp",
        "auto_trigger_events": ["settlement.completed"],
    }
    res = await pay.client.put("/v1/pay/offramp", json=enable, headers=auth)
    assert res.status_code == 422
    assert res.json() == {
        "error": "webhook_secret_required",
        "message": "Configure an active merchant webhook signing secret before enabling or testing off-ramp hooks",
    }
    async with sessionmaker() as db:
        assert await db.get(MerchantOfframpConfig, mid) is None

    # Saving disabled settings without an active webhook stays allowed.
    res = await pay.client.put(
        "/v1/pay/offramp", json={"enabled": False, "webhook_url": "https://hooks.example.com/offramp"}, headers=auth
    )
    assert res.status_code == 200, res.text

    res = await pay.client.post("/v1/pay/offramp/test", headers=auth)
    assert res.status_code == 422
    assert res.json()["error"] == "webhook_secret_required"

    # With an active webhook secret, enabling and testing work.
    await _seed_webhook(sessionmaker, mid)
    res = await pay.client.put("/v1/pay/offramp", json=enable, headers=auth)
    assert res.status_code == 200, res.text


async def test_offramp_auto_trigger_skips_when_secret_removed(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    from sqlalchemy import update

    mid, auth = await _merchant(sessionmaker, "offramp-secret-gone")
    await _seed_webhook(sessionmaker, mid)
    await _enable_offramp(pay, auth)
    async with sessionmaker() as db:
        await db.execute(update(Webhook).where(Webhook.merchant_id == mid).values(is_active=False))
        await db.commit()
    cap = _Capture()
    set_offramp_dispatch_client(cap.client)
    try:
        async with sessionmaker() as db:
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_STABLECOIN_SETTLED,
                data={"session_id": "pay_s1", "order_id": "ord_s1", "amount_usd": "40.00", "rail": "base:usdc"},
                source_id="src_secret_gone",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert cap.requests == []
    finally:
        set_offramp_dispatch_client(None)
        await cap.client.aclose()


async def test_offramp_rolled_back_transaction_dispatches_nothing(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "offramp-rollback")
    await _seed_webhook(sessionmaker, mid)
    await _enable_offramp(pay, auth)
    cap = _Capture()
    set_offramp_dispatch_client(cap.client)
    try:
        async with sessionmaker() as db:
            queued = await pay_phase_c.dispatch_offramp_hook_if_eligible(
                db,
                merchant_id=mid,
                trigger_event="settlement.completed",
                data={"session_id": "pay_r1", "order_id": "ord_r1", "amount_usd": "40.00"},
                source_id="src_rb",
            )
            assert queued is not None
            # Nothing is sent before the commit.
            await drain_offramp_tasks()
            assert cap.requests == []
            await db.rollback()
        await drain_offramp_tasks()
        assert cap.requests == []

        # Session closed without commit (implicit rollback) also sends nothing.
        async with sessionmaker() as db:
            await enqueue_pay_events(
                db,
                merchant_id=mid,
                event_type=EVENT_STABLECOIN_SETTLED,
                data={"session_id": "pay_r2", "order_id": "ord_r2", "amount_usd": "40.00"},
                source_id="src_rb2",
            )
        await drain_offramp_tasks()
        assert cap.requests == []

        # A later commit on a fresh transaction does not resurrect the rolled-back dispatch.
        async with sessionmaker() as db:
            await db.commit()
        await drain_offramp_tasks()
        assert cap.requests == []
    finally:
        set_offramp_dispatch_client(None)
        await cap.client.aclose()


async def test_offramp_dedupes_settlement_ready_per_order(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "offramp-dedupe")
    await _seed_webhook(sessionmaker, mid)
    await _enable_offramp(pay, auth, events=["payment.confirmed", "settlement.completed"])
    cap = _Capture()
    set_offramp_dispatch_client(cap.client)
    try:
        # Both triggers inside one transaction.
        async with sessionmaker() as db:
            await pay_phase_c.dispatch_offramp_hook_if_eligible(
                db,
                merchant_id=mid,
                trigger_event="payment.confirmed",
                data={"session_id": "pay_d1", "order_id": "ord_d1", "amount_usd": "40.00", "rail": "kas:kaspa"},
                source_id="src_d1a",
            )
            await pay_phase_c.dispatch_offramp_hook_if_eligible(
                db,
                merchant_id=mid,
                trigger_event="settlement.completed",
                data={"session_id": "pay_d1", "order_id": "ord_d1", "amount_usd": "40.00", "rail": "kas:kaspa"},
                source_id="src_d1b",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(cap.requests) == 1
        body = json.loads(cap.requests[0].content)
        assert body["data"]["settlement_asset"] == "KAS"

        # The same order in a later, separate transaction is still deduped.
        async with sessionmaker() as db:
            await pay_phase_c.dispatch_offramp_hook_if_eligible(
                db,
                merchant_id=mid,
                trigger_event="settlement.completed",
                data={"session_id": "pay_d1", "order_id": "ord_d1", "amount_usd": "40.00", "rail": "kas:kaspa"},
                source_id="src_d1c",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(cap.requests) == 1

        # A different order dispatches.
        async with sessionmaker() as db:
            await pay_phase_c.dispatch_offramp_hook_if_eligible(
                db,
                merchant_id=mid,
                trigger_event="settlement.completed",
                data={"session_id": "pay_d2", "order_id": "ord_d2", "amount_usd": "40.00", "rail": "base:usdt"},
                source_id="src_d2",
            )
            await db.commit()
        await drain_offramp_tasks()
        assert len(cap.requests) == 2
        assert json.loads(cap.requests[1].content)["data"]["settlement_asset"] == "USDT"
    finally:
        set_offramp_dispatch_client(None)
        await cap.client.aclose()


@pytest.mark.parametrize("bad", ["1e2", "1_000", "+5", "-1", "\u0661\u0660", "10000000", "1.234", " 5", ""])
async def test_offramp_min_usd_strict_ascii_regex(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], bad: str
) -> None:
    _, auth = await _merchant(sessionmaker, f"offramp-minbad-{uuid.uuid4().hex[:6]}")
    res = await pay.client.put("/v1/pay/offramp", json={"enabled": False, "min_usd": bad}, headers=auth)
    assert res.status_code == 422, f"{bad!r}: {res.status_code} {res.text}"


@pytest.mark.parametrize(
    ("good", "expected"),
    [("0", "0.00"), ("25", "25.00"), ("25.50", "25.50"), (25, "25.00"), (25.5, "25.50")],
)
async def test_offramp_min_usd_accepts_plain_decimals(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], good: str | int | float, expected: str
) -> None:
    _, auth = await _merchant(sessionmaker, f"offramp-mingood-{uuid.uuid4().hex[:6]}")
    res = await pay.client.put("/v1/pay/offramp", json={"enabled": False, "min_usd": good}, headers=auth)
    assert res.status_code == 200, res.text
    assert res.json()["config"]["min_usd"] == expected


async def test_backslash_rejected_in_webhook_and_widget_urls(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, auth = await _merchant(sessionmaker, "offramp-backslash")
    res = await pay.client.put(
        "/v1/pay/offramp",
        json={"enabled": False, "webhook_url": "https://hooks.example.com/a\\b"},
        headers=auth,
    )
    assert res.status_code == 422, res.text

    seed = await seed_endpoint(sessionmaker, slug="onramp-backslash", address=OTHER_ADDRESS)
    mid = seed.merchant_id
    session = await _store_session(pay, merchant_id=str(mid))
    try:
        _patch_onramp_env(monkeypatch, provider="moonpay", widget_url="https://buy.example.com/\\widget")
        r = await pay.client.post(f"/v1/pay/sessions/{session.session_id}/onramp")
        assert r.status_code == 200
        assert r.json()["enabled"] is False
        assert r.json()["reason"] == "onramp_not_configured"
    finally:
        _patch_onramp_env(monkeypatch, provider=None, widget_url=None)
