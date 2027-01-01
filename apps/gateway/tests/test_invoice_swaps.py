"""Targeted tests for Pay any invoice gateway APIs (/v1/invoice-swaps)."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from kaspa import PrivateKey
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.invoice_swaps_service import (
    InvoiceSwapError,
    _amount_out_of_range,
    _record_outreach_lead_if_eligible,
    build_config_response,
    normalize_public_store_domain,
)
from app.models import (
    ExternalInvoiceEvent,
    ExternalInvoicePayment,
    ExternalInvoiceQuote,
    MerchantOutreachLead,
    OutreachSuppression,
    PayOrder,
    StablecoinSettlement,
)
from tests.conftest import PAYER_ADDRESS, bearer, seed_endpoint

BASE_RECIPIENT = "0x1111111111111111111111111111111111111111"
BASE_RECIPIENT_2 = "0x2222222222222222222222222222222222222222"
BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
SOLANA_RECIPIENT = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
MAINNET_ADDR = PrivateKey("09" * 32).to_address("mainnet").to_string()
TEST_SECRET = "s" * 40


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_invoice_swap_rows(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[None]:
    yield
    async with sessionmaker() as db:
        await db.execute(delete(ExternalInvoiceEvent))
        await db.execute(delete(ExternalInvoicePayment))
        await db.execute(delete(ExternalInvoiceQuote))
        await db.execute(delete(MerchantOutreachLead))
        await db.execute(delete(OutreachSuppression))
        await db.execute(delete(StablecoinSettlement))
        await db.commit()


def _future_iso(seconds: int = 1800) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


def _quote_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "chain": "base",
        "asset": "USDC",
        "recipient_address": BASE_RECIPIENT,
        "amount": "25.00",
        "invoice_expires_at": _future_iso(1800),
        "refund_address": PAYER_ADDRESS,
        "source": "web",
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_config_returns_four_active_rails_and_zero_fee(client: httpx.AsyncClient) -> None:
    resp = await client.get("/v1/invoice-swaps/config")
    assert resp.status_code == 200
    data = resp.json()
    assert data["enabled"] is True
    assert data["simulated"] is True
    assert data["network"] == "kaspa:testnet-10"
    assert data["limits"]["platform_fee_bps"] == 0
    assert "partner_commission_bps" not in data["limits"]
    assert "commission" not in resp.text.lower()
    assert data["limits"]["min_payment_usd"] == "0"
    assert data["limits"]["min_payment_usd_exclusive"] is True
    assert data["limits"]["max_payment_usd"] == "250"
    assert data["limits"]["min_deposit_kas"] == "5"
    rails = {r["rail"]: r for r in data["rails"]}
    assert set(rails.keys()) == {"base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"}
    assert rails["base:usdc"]["x402_supported"] is True
    assert rails["base:usdt"]["x402_supported"] is False
    assert rails["bnb:usdt"]["x402_supported"] is False
    assert rails["solana:usdt"]["x402_supported"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["300.00", "100.01", "0", "-1", "abc", "0.01", "1.1234567"])
async def test_amount_errors_report_active_limits(
    client: httpx.AsyncClient, override_settings: Any, amount: str
) -> None:
    override_settings(swap_beta_max_checkout_usd="100")
    config = await client.get("/v1/invoice-swaps/config")
    assert config.status_code == 200
    assert config.json()["limits"]["max_payment_usd"] == "100"
    response = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(amount=amount))
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["error"] == "amount_out_of_range"
    assert "greater than $0" in body["message"]
    assert "no more than $100" in body["message"]
    assert body["detail"] == {
        "min_payment_usd": "0",
        "min_payment_usd_exclusive": True,
        "max_payment_usd": "100",
        "min_deposit_kas": "5",
    }


def test_live_amount_error_reports_quote_limits() -> None:
    settings = get_settings().model_copy(
        update={"swap_provider_mode": "live", "swap_beta_max_checkout_usd": Decimal("180")}
    )
    error = _amount_out_of_range(settings, min_deposit_kas=Decimal("7.5"), max_deposit_kas=Decimal("4000"))
    assert error.status_code == 422
    assert error.detail is not None
    assert error.detail.min_deposit_kas == "7.5"
    assert error.detail.max_deposit_kas == "4000"
    assert "no more than $180" in error.message
    assert "at least 7.5 KAS and no more than 4000 KAS" in error.message

    live = build_config_response(settings).model_dump(mode="json")
    assert live["limits"]["min_deposit_kas"] is None
    assert "partner_commission_bps" not in live["limits"]


@pytest.mark.asyncio
async def test_quote_validation_refusals(client: httpx.AsyncClient) -> None:
    # Unsupported chain/token
    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(chain="ethereum", asset="USDC"))
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(chain="tron", asset="USDT"))
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    # x402 restricted to base:usdc only
    r = await client.post(
        "/v1/invoice-swaps/quotes",
        json=_quote_payload(chain="solana", asset="USDT", recipient_address=SOLANA_RECIPIENT, source="x402"),
    )
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    # Memo / destination tag / call data refused
    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(memo="inv-123"))
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(call_data="0xdeadbeef"))
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    # Burn address and known token contract refused
    r = await client.post(
        "/v1/invoice-swaps/quotes",
        json=_quote_payload(recipient_address="0x0000000000000000000000000000000000000000"),
    )
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(recipient_address=BASE_USDC_CONTRACT))
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_asset"

    # Short TTL refused (< 600s)
    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(invoice_expires_at=_future_iso(120)))
    assert r.status_code == 422
    assert r.json()["error"] == "invoice_expiring"

    # Amount above single-payment $250 cap refused
    r = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(amount="300.00"))
    assert r.status_code == 422
    assert r.json()["error"] == "amount_out_of_range"

    # Wrong-network refund address refused
    r = await client.post(
        "/v1/invoice-swaps/quotes",
        json=_quote_payload(refund_address=MAINNET_ADDR),
    )
    assert r.status_code == 422
    assert r.json()["error"] == "invalid_request"


@pytest.mark.asyncio
async def test_happy_path_quote_create_submit_sync_and_idempotency(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    q_resp = await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(amount="10.50"))
    assert q_resp.status_code == 201
    quote = q_resp.json()
    assert quote["platform_fee_sompi"] == 0
    assert quote["total_buyer_sompi"] == quote["deposit_amount_sompi"]
    assert quote["simulated"] is True

    idem_key = f"idem-{uuid.uuid4()}"
    headers = {"Idempotency-Key": idem_key, "X-Payment-Secret": TEST_SECRET}
    create_body = {
        "quote_id": quote["quote_id"],
        "max_total_kas": str(Decimal(quote["total_buyer_kas"]) + Decimal("5")),
        "confirmed": True,
        "store_domain": "acme-store.com",
        "outreach_opt_in": True,
    }

    # max_total_kas below quote is refused before consuming quote
    too_low = dict(create_body, max_total_kas="0.0001")
    low_resp = await client.post("/v1/invoice-swaps/payments", json=too_low, headers=headers)
    assert low_resp.status_code == 422
    assert low_resp.json()["error"] == "price_guard"

    p_resp = await client.post("/v1/invoice-swaps/payments", json=create_body, headers=headers)
    assert p_resp.status_code == 201
    payment = p_resp.json()
    payment_id = payment["payment_id"]
    assert payment["status"] == "awaiting_payment"
    assert payment["platform_fee_sompi"] == 0
    assert payment["deposit_address"].startswith("kaspatest:")

    # Idempotent replay returns same payment
    replay = await client.post("/v1/invoice-swaps/payments", json=create_body, headers=headers)
    assert replay.status_code == 201
    assert replay.json()["payment_id"] == payment_id

    # Idempotent replay with different body -> 409
    bad_replay = await client.post(
        "/v1/invoice-swaps/payments",
        json=dict(create_body, outreach_opt_in=False),
        headers=headers,
    )
    assert bad_replay.status_code == 409
    assert bad_replay.json()["error"] == "conflict"

    # GET requires valid X-Payment-Secret
    no_secret = await client.get(f"/v1/invoice-swaps/payments/{payment_id}")
    assert no_secret.status_code == 404
    ok_get = await client.get(f"/v1/invoice-swaps/payments/{payment_id}", headers={"X-Payment-Secret": TEST_SECRET})
    assert ok_get.status_code == 200
    assert ok_get.json()["payment_id"] == payment_id

    # Submit Kaspa deposit txid
    txid = "a" * 64
    sub = await client.post(
        f"/v1/invoice-swaps/payments/{payment_id}/payment",
        json={"txid": txid},
        headers={"X-Payment-Secret": TEST_SECRET},
    )
    assert sub.status_code == 200
    assert sub.json()["status"] == "confirming"
    assert sub.json()["buyer_kas_txid"] == txid

    # Sync moves simulated payment to delivered
    synced = await client.post(
        f"/v1/invoice-swaps/payments/{payment_id}/sync",
        headers={"X-Payment-Secret": TEST_SECRET},
    )
    assert synced.status_code == 200
    sdata = synced.json()
    assert sdata["status"] == "delivered"
    assert sdata["payout_tx_hash"] is not None
    assert sdata["actual_output_atomic"] == quote["output_amount_atomic"]

    # Testnet delivery must NEVER create outreach leads
    async with sessionmaker() as db:
        leads = (await db.execute(select(MerchantOutreachLead))).scalars().all()
        assert leads == []


@pytest.mark.asyncio
async def test_cancel_and_simulated_scenarios(client: httpx.AsyncClient) -> None:
    q = (await client.post("/v1/invoice-swaps/quotes", json=_quote_payload())).json()
    p = (
        await client.post(
            "/v1/invoice-swaps/payments",
            json={"quote_id": q["quote_id"], "max_total_kas": "100000", "confirmed": True},
            headers={"Idempotency-Key": f"cancel-{uuid.uuid4()}", "X-Payment-Secret": TEST_SECRET},
        )
    ).json()
    c = await client.post(
        f"/v1/invoice-swaps/payments/{p['payment_id']}/cancel",
        headers={"X-Payment-Secret": TEST_SECRET},
    )
    assert c.status_code == 200
    assert c.json()["status"] == "cancelled"

    q2 = (
        await client.post(
            "/v1/invoice-swaps/quotes",
            json=_quote_payload(test_scenario="refunded", recipient_address=BASE_RECIPIENT_2),
        )
    ).json()
    p2 = (
        await client.post(
            "/v1/invoice-swaps/payments",
            json={"quote_id": q2["quote_id"], "max_total_kas": "100000", "confirmed": True},
            headers={"Idempotency-Key": f"refund-{uuid.uuid4()}", "X-Payment-Secret": TEST_SECRET},
        )
    ).json()
    await client.post(
        f"/v1/invoice-swaps/payments/{p2['payment_id']}/payment",
        json={"txid": "b" * 64},
        headers={"X-Payment-Secret": TEST_SECRET},
    )
    s2 = await client.post(
        f"/v1/invoice-swaps/payments/{p2['payment_id']}/sync",
        headers={"X-Payment-Secret": TEST_SECRET},
    )
    assert s2.status_code == 200
    assert s2.json()["status"] == "refunded"
    assert s2.json()["refund_txid"] is not None


@pytest.mark.asyncio
async def test_x402_mock_endpoint_and_single_use_enforcement(client: httpx.AsyncClient) -> None:
    chal_resp = await client.get("/v1/invoice-swaps/test-x402")
    assert chal_resp.status_code == 402
    hdr = chal_resp.headers.get("PAYMENT-REQUIRED")
    assert hdr is not None
    decoded = json.loads(base64.b64decode(hdr))
    accept = decoded["accepts"][0]
    assert accept["network"] == "eip155:8453"
    assert accept["extra"]["assetTransferMethod"] == "transaction-proof"
    pay_to = accept["payTo"]

    q1 = await client.post(
        "/v1/invoice-swaps/quotes",
        json=_quote_payload(source="x402", recipient_address=pay_to, amount="1.00"),
    )
    assert q1.status_code == 201
    p1 = await client.post(
        "/v1/invoice-swaps/payments",
        json={"quote_id": q1.json()["quote_id"], "max_total_kas": "100000", "confirmed": True},
        headers={"Idempotency-Key": f"x402-1-{uuid.uuid4()}", "X-Payment-Secret": TEST_SECRET},
    )
    assert p1.status_code == 201

    q2 = await client.post(
        "/v1/invoice-swaps/quotes",
        json=_quote_payload(source="x402", recipient_address=pay_to, amount="1.00"),
    )
    assert q2.status_code == 409
    assert q2.json()["error"] == "duplicate_invoice"

    sig = base64.b64encode(json.dumps({"payload": {"txHash": "c" * 64}}).encode()).decode()
    ok = await client.get("/v1/invoice-swaps/test-x402", headers={"PAYMENT-SIGNATURE": sig})
    assert ok.status_code == 200
    assert ok.json()["delivered"] is True


@pytest.mark.asyncio
async def test_shared_daily_global_cap_with_stablecoin_settlements(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: Any
) -> None:
    override_settings(
        swap_beta_max_checkout_usd="100",
        swap_beta_daily_merchant_cap_usd="100",
        swap_beta_daily_global_cap_usd="120",
    )
    seed = await seed_endpoint(sessionmaker, slug=f"cap-{uuid.uuid4().hex[:8]}", address=PAYER_ADDRESS)
    auth = bearer(seed.api_key)
    session_id = "pay_" + uuid.uuid4().hex
    now = datetime.now(UTC)
    async with sessionmaker() as db:
        db.add(
            PayOrder(
                id=uuid.uuid4(),
                session_id=session_id,
                merchant_id=seed.merchant_id,
                status="pending",
                reconciliation_status="pending",
                demo=False,
                merchant_authenticated=True,
                settlement_asset="USDC",
                settlement_chain="base",
                rail="usdc:base",
                settlement_address=BASE_RECIPIENT,
                deposit_address=BASE_RECIPIENT,
                amount_usd=Decimal("80.00"),
                gross_sompi=10_000_000_000,
                kas_usd_rate=Decimal("0.10"),
                platform_fee_sompi=150_000_000,
                platform_fee_usd=Decimal("0.19"),
                net_settlement_sompi=9_850_000_000,
                net_settlement_usd=Decimal("79.81"),
                receipt_id="rcpt_" + uuid.uuid4().hex,
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
            )
        )
        await db.commit()
    s_resp = await client.post(
        "/v1/pay/stablecoin/settlements",
        json={
            "session_id": session_id,
            "settlement_rail": "base:usdc",
            "merchant_payout_address": BASE_RECIPIENT,
            "buyer_refund_address": PAYER_ADDRESS,
        },
        headers=auth,
    )
    assert s_resp.status_code == 201, s_resp.text

    # $50 invoice swap exceeds the shared $120/day cap ($80 + $50 > $120)
    q_big = (await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(amount="50.00"))).json()
    p_big = await client.post(
        "/v1/invoice-swaps/payments",
        json={"quote_id": q_big["quote_id"], "max_total_kas": "100000", "confirmed": True},
        headers={"Idempotency-Key": f"cap-big-{uuid.uuid4()}", "X-Payment-Secret": TEST_SECRET},
    )
    assert p_big.status_code == 422
    assert p_big.json()["error"] == "amount_out_of_range"

    # $30 invoice swap fits within the remaining $40 shared cap
    q_small = (await client.post("/v1/invoice-swaps/quotes", json=_quote_payload(amount="30.00"))).json()
    p_small = await client.post(
        "/v1/invoice-swaps/payments",
        json={"quote_id": q_small["quote_id"], "max_total_kas": "100000", "confirmed": True},
        headers={"Idempotency-Key": f"cap-small-{uuid.uuid4()}", "X-Payment-Secret": TEST_SECRET},
    )
    assert p_small.status_code == 201


@pytest.mark.asyncio
async def test_country_and_sanctions_screening(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sanctions_file = tmp_path / "sanctions.json"
    sanctions_file.write_text(json.dumps({"addresses": [BASE_RECIPIENT_2]}), encoding="utf-8")
    monkeypatch.setenv("INVOICE_SWAPS_SANCTIONS_PATH", str(sanctions_file))
    monkeypatch.setenv("INVOICE_SWAPS_BLOCKED_COUNTRIES", "KP,IR")
    get_settings.cache_clear()
    try:
        r_geo = await client.post(
            "/v1/invoice-swaps/quotes",
            json=_quote_payload(),
            headers={"cf-ipcountry": "KP"},
        )
        assert r_geo.status_code == 403
        assert r_geo.json()["error"] == "payment_unavailable"

        r_sanc = await client.post(
            "/v1/invoice-swaps/quotes",
            json=_quote_payload(recipient_address=BASE_RECIPIENT_2),
        )
        assert r_sanc.status_code == 403
        assert r_sanc.json()["error"] == "payment_unavailable"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_outreach_lead_mainnet_opt_in_and_suppression(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    assert normalize_public_store_domain("https://Shop.Example.com") == "shop.example.com"
    for bad in ("localhost", "127.0.0.1", "internal.local", "https://shop.example.com/path"):
        with pytest.raises(InvoiceSwapError):
            normalize_public_store_domain(bad)

    now = datetime(2027, 1, 6, 12, 0, tzinfo=UTC)  # Wednesday -> Monday is 2027-01-04
    payment = ExternalInvoicePayment(
        quote_id=uuid.uuid4(),
        network="kaspa:mainnet",
        source="web",
        rail="base:usdc",
        chain="base",
        asset="USDC",
        recipient_address=BASE_RECIPIENT,
        amount_decimal="10.00",
        amount_atomic=Decimal("10000000"),
        amount_usd=Decimal("10.000000"),
        refund_address=PAYER_ADDRESS,
        store_domain="shop.example.com",
        outreach_opt_in=True,
        outreach_recorded=False,
        provider="live",
        deposit_amount_sompi=100_000_000,
        platform_fee_sompi=0,
        total_buyer_sompi=100_000_000,
        oracle_kas_usd=Decimal("0.10"),
        spread_bps=10,
        quote_expires_at=now,
        send_expires_at=now,
        invoice_expires_at=now,
        unpaid_expires_at=now,
        status="delivered",
        secret_hash="0" * 64,
        idempotency_key_hash="1" * 64,
        request_body_hash="2" * 64,
        simulated=False,
    )
    async with sessionmaker() as db:
        await _record_outreach_lead_if_eligible(db, payment, now=now)
        await db.commit()

        lead = await db.get(MerchantOutreachLead, "shop.example.com")
        assert lead is not None
        assert lead.seen_count == 1
        assert str(lead.first_seen_week) == "2027-01-04"

        suppressed_domain = "optout.example.com"
        db.add(OutreachSuppression(domain_sha256=hashlib.sha256(suppressed_domain.encode("utf-8")).hexdigest()))
        await db.commit()
        payment.store_domain = suppressed_domain
        payment.outreach_recorded = False
        await _record_outreach_lead_if_eligible(db, payment, now=now)
        await db.commit()
        assert await db.get(MerchantOutreachLead, suppressed_domain) is None


def test_mainnet_defaults_off_and_openapi_byte_identical() -> None:
    mainnet_settings = Settings(
        kaspa_network="kaspa:mainnet",
        kasgate_treasury_address=MAINNET_ADDR,
        encryption_key=get_settings().encryption_key,
        redis_url="redis://:k9X2mQp7vR4nL8wZ@redis.internal:6379/0",
        database_url="postgresql+asyncpg://kgapp:k9X2mQp7vR4nL8wZ@db.internal/kasgate",
        kaspa_rpc_url="wss://node.kasgate.app:17110",
        public_base_url="https://gw.kasgate.app",
        cors_origins=["https://kasgate.app"],
        gateway_public_hostnames=["gw.kasgate.app"],
        gateway_public_ips=["198.51.100.1"],
    )
    assert mainnet_settings.invoice_swaps_active is False

    repo_root = Path(__file__).resolve().parents[3]
    docs_yaml = (repo_root / "docs/openapi/kasgate-402.v1.yaml").read_bytes()
    static_yaml = (repo_root / "apps/gateway/app/static/kasgate-402.v1.yaml").read_bytes()
    assert docs_yaml == static_yaml
    text = docs_yaml.decode("utf-8")
    for path in (
        "/v1/invoice-swaps/config:",
        "/v1/invoice-swaps/quotes:",
        "/v1/invoice-swaps/payments:",
        "/v1/invoice-swaps/payments/{payment_id}:",
        "/v1/invoice-swaps/payments/{payment_id}/payment:",
        "/v1/invoice-swaps/payments/{payment_id}/sync:",
        "/v1/invoice-swaps/payments/{payment_id}/cancel:",
    ):
        assert path in text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/invoice-swaps/quotes", "/v1/invoice-swaps/payments"])
@pytest.mark.parametrize("body", [None, {}, "malformed"])
@pytest.mark.parametrize("switch", ["disabled", "kill_switch"])
async def test_disabled_invoice_swaps_return_503_before_body_validation(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str, body: Any, switch: str
) -> None:
    settings = get_settings()
    if switch == "disabled":
        off = settings.model_copy(update={"invoice_swaps_enabled": False})
    else:
        off = settings.model_copy(update={"invoice_swaps_enabled": True, "invoice_swaps_kill_switch": True})
    monkeypatch.setattr("app.invoice_swaps_routes.get_settings", lambda: off)
    headers = {"Content-Type": "application/json"}
    if body is None:
        content = b""
    elif body == "malformed":
        content = b"{"
    else:
        content = json.dumps(body).encode()
    resp = await client.post(path, content=content, headers=headers)
    assert resp.status_code == 503, resp.text
    assert resp.json() == {"error": "payment_unavailable", "message": "Invoice swaps are currently unavailable."}

    on = settings.model_copy(update={"invoice_swaps_enabled": True, "invoice_swaps_kill_switch": False})
    monkeypatch.setattr("app.invoice_swaps_routes.get_settings", lambda: on)
    resp = await client.post(path, content=content, headers=headers)
    assert resp.status_code == 422, resp.text
