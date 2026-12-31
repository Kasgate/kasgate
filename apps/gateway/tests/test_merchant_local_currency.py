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
