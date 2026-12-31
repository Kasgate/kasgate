"""Merchant filing currency and local-currency checkout prices."""

# ruff: noqa: F811

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.fiat_fx import (
    FX_CACHE_KEY,
    fiat_to_usd,
    parse_fiat_amount,
    usd_per_unit,
)
from app.models import PayOrder
from app.pay_checkout import PayApiError, quote_sompi
from app.pay_ops import CSV_COLUMNS
from tests.conftest import alembic_config
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401
from tests.test_pay_csv_refund_rows import _export
from tests.test_pay_ops import _merchant, _settled

ECB_XML = (
    "<gesmes:Envelope xmlns:gesmes='http://www.gesmes.org/xml/2002-08-01'>"
    "<Cube><Cube time='{day}'>"
    "<Cube currency='USD' rate='1.10'/>"
    "<Cube currency='JPY' rate='165.00'/>"
    "<Cube currency='GBP' rate='0.85'/>"
    "<Cube currency='EUR-skip' rate='1'/>"
    "</Cube></Cube></gesmes:Envelope>"
)


def test_conversion_math_including_jpy() -> None:
    rates = {"USD": Decimal("1.10"), "JPY": Decimal("165.00"), "GBP": Decimal("0.85")}
    eur = usd_per_unit(rates, "EUR")
    jpy = usd_per_unit(rates, "JPY")
    assert eur == Decimal("1.10000000")
    assert jpy == Decimal("0.00666667")
    assert fiat_to_usd(Decimal("100"), eur) == Decimal("110.00")
    # 1500 JPY * (1.10 / 165) = 10.00 USD
    assert fiat_to_usd(Decimal("1500"), jpy) == Decimal("10.00")
    kas_usd = Decimal("0.10")
    sompi = quote_sompi(fiat_to_usd(Decimal("100"), eur), kas_usd)
    assert sompi == 1100 * 100_000_000
    assert parse_fiat_amount("1500", "JPY") == Decimal("1500")
    with pytest.raises(PayApiError) as exc:
        parse_fiat_amount("1500.5", "JPY")
    assert exc.value.code == "invalid_amount"


async def _seed_fx(pay: PayHarness, *, published: str, fetched_at: datetime | None = None) -> None:
    payload = {
        "published": published,
        "fetched_at": (fetched_at or datetime.now(UTC)).isoformat(),
        "rates": {"USD": "1.10", "JPY": "165.00", "GBP": "0.85"},
    }
    await pay.redis.set(FX_CACHE_KEY, json.dumps(payload))


async def test_filing_currency_validation(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    _, auth = await _merchant(pay, sessionmaker, "filing-currency")
    current = await pay.client.get("/v1/merchants/me", headers=auth)
    assert current.status_code == 200, current.text
    assert current.json()["filing_currency"] == "USD"
    assert current.json()["refund_basis_default"] == "kas_amount"
    updated = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "eur"}, headers=auth)
    assert updated.status_code == 200, updated.text
    assert updated.json()["filing_currency"] == "EUR"
    assert updated.json()["refund_basis_default"] == "kas_amount"
    bad = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "XXX"}, headers=auth)
    assert bad.status_code == 422, bad.text
    again = await pay.client.get("/v1/merchants/me", headers=auth)
    assert again.json()["filing_currency"] == "EUR"


async def test_local_price_stored_on_session_and_receipt(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "local-eur")
    await pay.client.patch("/v1/merchants/me", json={"filing_currency": "GBP"}, headers=auth)
    await _seed_fx(pay, published=datetime.now(UTC).date().isoformat())
    pay.oracle.rate = Decimal("0.10")
    created = await pay.client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": merchant_id,
            "fiat_amount": "100.00",
            "fiat_currency": "EUR",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": __import__("tests.conftest", fromlist=["MERCHANT_ADDRESS"]).MERCHANT_ADDRESS,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["fiat_currency"] == "EUR"
    assert body["fiat_amount"] == "100.00"
    assert body["amount_usd"] == "110.00"
    assert body["usd_fiat_rate"] == "1.10000000"
    assert body["kas_usd_rate"] == "0.10"
    assert body["filing_currency"] == "GBP"
    assert body["settlement_currency"] == "KAS"
    assert body["quoted_sompi"] >= 1100 * 100_000_000
    sid = body["session_id"]
    confirmed = await pay.confirm(sid, {"txid": pay.pay(body, "local-eur")})
    assert confirmed.status_code == 200, confirmed.text
    receipt = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert receipt.status_code == 200, receipt.text
    doc = receipt.json()
    assert doc["fiat_currency"] == "EUR"
    assert doc["fiat_amount"] == "100.00"
    assert doc["usd_fiat_rate"] == "1.10000000"
    assert Decimal(doc["kas_usd_rate"]) == Decimal("0.10")
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == sid))).scalar_one()
    assert order.price_currency == "EUR"
    assert order.fiat_amount == Decimal("100.00")
    assert order.usd_fiat_rate == Decimal("1.10000000")
    assert order.filing_currency == "GBP"


async def test_jpy_session_and_stale_fx_refusal(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "local-jpy")
    await _seed_fx(pay, published=datetime.now(UTC).date().isoformat())
    pay.oracle.rate = Decimal("0.10")
    address = __import__("tests.conftest", fromlist=["MERCHANT_ADDRESS"]).MERCHANT_ADDRESS
    created = await pay.client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": merchant_id,
            "fiat_amount": "1500",
            "fiat_currency": "JPY",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": address,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    assert created.json()["fiat_amount"] == "1500"
    assert created.json()["amount_usd"] == "10.00"
    fractional = await pay.client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": merchant_id,
            "fiat_amount": "1500.5",
            "fiat_currency": "JPY",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": address,
        },
        headers=auth,
    )
    assert fractional.status_code == 422
    stale_day = (datetime.now(UTC).date() - timedelta(days=8)).isoformat()
    await _seed_fx(pay, published=stale_day)
    refused = await pay.client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": merchant_id,
            "fiat_amount": "10.00",
            "fiat_currency": "EUR",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": address,
        },
        headers=auth,
    )
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"] == "fx_rate_unavailable"
    assert "ecb" not in refused.text.lower()


async def test_cache_hit_does_not_refetch(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "fx-cache")
    await _seed_fx(pay, published=datetime.now(UTC).date().isoformat())
    calls = {"n": 0}
    client = pay.app.state.http_client
    original = client.get

    async def counting(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        return await original(*args, **kwargs)

    client.get = counting  # type: ignore[method-assign]
    address = __import__("tests.conftest", fromlist=["MERCHANT_ADDRESS"]).MERCHANT_ADDRESS
    for _ in range(2):
        created = await pay.client.post(
            "/v1/pay/sessions",
            json={
                "merchant_id": merchant_id,
                "fiat_amount": "10.00",
                "fiat_currency": "GBP",
                "settlement_asset": "KAS",
                "settlement_chain": "kaspa",
                "settlement_address": address,
            },
            headers=auth,
        )
        assert created.status_code == 201, created.text
    assert calls["n"] == 0


async def test_csv_filing_columns_and_blank_legacy_rows(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "filing-csv")
    await _seed_fx(pay, published=datetime.now(UTC).date().isoformat())
    settled = await _settled(pay, merchant_id, auth, "filing-csv")
    sid = settled["session_id"]
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == sid))).scalar_one()
        order.filing_currency = None
        order.kas_filing_rate_at_sale = None
        await db.commit()
    header, rows = await _export(pay, auth)
    assert header[-3:] == ["filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund"]
    assert header[-4] == "refund_usd_value"
    assert list(CSV_COLUMNS[-3:]) == header[-3:]
    assert rows[0]["filing_currency"] == ""
    assert rows[0]["kas_filing_rate_at_sale"] == ""
    assert rows[0]["kas_filing_rate_at_refund"] == ""


def test_single_migration_head() -> None:
    scripts = ScriptDirectory.from_config(alembic_config("postgresql+asyncpg://unused/unused"))
    assert scripts.get_heads() == ["0043_merchant_local_currency"]
    revision = scripts.get_revision("0043_merchant_local_currency")
    assert revision.down_revision == "0042_refund_kas_usd_rate"


async def test_stablecoin_local_price_converts_to_usd_and_discloses(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    from tests.conftest import MERCHANT_ADDRESS
    from tests.test_pay_checkout import EVM_ADDRESS

    merchant_id, auth = await _merchant(pay, sessionmaker, "local-stable")
    await _seed_fx(pay, published=datetime.now(UTC).date().isoformat())
    created = await pay.client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": merchant_id,
            "fiat_amount": "100.00",
            "fiat_currency": "EUR",
            "settlement_asset": "USDC",
            "settlement_chain": "base",
            "settlement_address": EVM_ADDRESS,
            "demo": True,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["amount_usd"] == "110.00"
    assert body["fiat_currency"] == "EUR"
    assert body["settlement_currency"] == "USD"
    assert "USD" in body["settlement_currency_note"]
    assert "stablecoin" in body["settlement_currency_note"].lower()
    assert MERCHANT_ADDRESS


# ---------------------------------------------------------------- 3a sweep LOWs


def test_profile_only_agent_endpoint_read_proxy_url_is_none() -> None:
    import uuid
    from typing import Any

    from app.schemas import EndpointRead

    now = datetime.now(UTC)
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "merchant_id": uuid.uuid4(),
        "slug": "agent-profile-only",
        "name": "Profile Only Agent",
        "description": "Non chargeable agent listing",
        "category": "agents",
        "upstream_url": "",
        "listing_type": "agent",
        "price_currency": "KAS",
        "price_sompi": None,
        "price_usd_micros": None,
        "allowed_methods": ["GET"],
        "is_active": True,
        "is_public_listed": True,
        "created_at": now,
        "updated_at": now,
    }
    profile_only = EndpointRead.model_validate(base)
    assert profile_only.proxy_url is None

    chargeable = EndpointRead.model_validate({**base, "slug": "agent-paid", "upstream_url": "https://example.com/a"})
    assert chargeable.proxy_url is not None
    assert chargeable.proxy_url.endswith("/p/agent-paid")

    api_listing = EndpointRead.model_validate(
        {**base, "slug": "api-item", "listing_type": "api", "upstream_url": "https://example.com/api"}
    )
    assert api_listing.proxy_url is not None
    assert api_listing.proxy_url.endswith("/p/api-item")


async def test_refund_create_honors_idempotency_key(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    merchant, auth = await _merchant(pay, sessionmaker, "refund-idem")
    session_id = (await _settled(pay, merchant, auth, "refund-idem"))["session_id"]
    headers = {**auth, "Idempotency-Key": "refund-idem-key-001"}
    body = {"asset": "KAS", "amount_kas": "10", "reason": "duplicate charge"}

    first = await pay.client.post(f"/v1/pay/orders/{session_id}/refunds", headers=headers, json=body)
    assert first.status_code == 201, first.text
    first_data = first.json()

    # Same key + same body returns the original refund without creating a duplicate.
    replay = await pay.client.post(f"/v1/pay/orders/{session_id}/refunds", headers=headers, json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["refund_id"] == first_data["refund_id"]

    listed = await pay.client.get(f"/v1/pay/orders/{session_id}/refunds", headers=auth)
    assert listed.status_code == 200
    assert len(listed.json()["refunds"]) == 1

    # Same key + different body returns 409 idempotency_conflict.
    conflict = await pay.client.post(
        f"/v1/pay/orders/{session_id}/refunds",
        headers=headers,
        json={"asset": "KAS", "amount_kas": "20", "reason": "different amount"},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "idempotency_conflict"

    # Invalid Idempotency-Key returns 422 invalid_idempotency_key.
    bad = await pay.client.post(
        f"/v1/pay/orders/{session_id}/refunds",
        headers={**auth, "Idempotency-Key": "bad key with spaces!"},
        json=body,
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"] == "invalid_idempotency_key"


def test_openapi_3a_sweep_lows() -> None:
    from pathlib import Path

    import yaml

    from tests.test_openapi_runtime_responses import errors

    repo_root = Path(__file__).resolve().parents[3]
    static_path = repo_root / "apps/gateway/app/static/kasgate-402.v1.yaml"
    docs_path = repo_root / "docs/openapi/kasgate-402.v1.yaml"
    assert static_path.read_bytes() == docs_path.read_bytes()

    spec = yaml.safe_load(static_path.read_text())
    schemas = spec["components"]["schemas"]

    # ChannelOffer includes one_step_supported and validates TN10 payload.
    co_schema = schemas["ChannelOffer"]
    assert co_schema["properties"]["one_step_supported"]["type"] == "boolean"
    assert co_schema["properties"]["one_step_supported"]["default"] is True
    assert not errors(
        {
            "scheme": "kasgate-channel-v1",
            "network": "kaspa:testnet-10",
            "price_sompi": 100000,
            "header": "X-KasGate-Channel-Voucher",
            "params_url": "https://testnet.kasgate.app/v1/channels/params",
            "open_url": "/v1/channels",
            "one_step_supported": True,
        },
        co_schema,
    )

    # /p/{slug} and /p/{slug}/{path} document offset, 401, and {detail} on 400.
    assert "ProxyQueryOffset" in spec["components"]["parameters"]
    for path_key in ("/p/{slug}", "/p/{slug}/{path}"):
        op = spec["paths"][path_key]["get"]
        param_refs = [item.get("$ref") for item in op["parameters"]]
        assert "#/components/parameters/ProxyQueryOffset" in param_refs
        assert op["responses"]["401"]["$ref"] == "#/components/responses/ProxyUnauthorized"

    assert not errors(
        {"error": "invalid_agent_key", "code": "invalid_agent_key", "message": "Invalid agent budget key."},
        schemas["AgentKeyUnauthorizedError"],
    )
    assert not errors({"detail": "Invalid address"}, schemas["ProxyBadRequestError"])

    # Refund create documents Idempotency-Key and MerchantAccount documents filing_currency.
    refund_params = spec["paths"]["/v1/pay/orders/{session_id}/refunds"]["post"]["parameters"]
    assert any(p.get("name") == "Idempotency-Key" and p.get("in") == "header" for p in refund_params)
    assert "filing_currency" in schemas["MerchantAccount"]["properties"]
    assert "filing_currency" in schemas["MerchantAccountUpdate"]["properties"]
