"""KAS/USD rate captured when a KasGate Pay refund completes."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import logging
from decimal import Decimal

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import PayRefund
from app.pay_ops import CSV_COLUMNS
from tests.conftest import OTHER_ADDRESS, alembic_config
from tests.test_pay_checkout import (  # noqa: F401
    STUB_DAA,
    PayHarness,
    _tx,
    pay,
)
from tests.test_pay_csv_refund_rows import ORIGINAL_COLUMNS, _export
from tests.test_pay_ops import _merchant, _settled
from tests.test_refund_api_gaps import _add_refund, _stable_refund


async def _pending(
    pay: PayHarness, maker: async_sessionmaker[AsyncSession], slug: str
) -> tuple[dict[str, str], str, str]:
    merchant_id, auth = await _merchant(pay, maker, slug)
    settled = await _settled(pay, merchant_id, auth, slug + "-pay")
    sid = settled["session_id"]
    created = await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "2"}, headers=auth)
    assert created.status_code == 201, created.text
    assert created.json()["refund_kas_usd_rate"] is None
    assert created.json()["refund_usd_value"] is None
    return auth, sid, created.json()["refund_id"]


def _payout(pay: PayHarness, slug: str) -> dict[str, str]:
    payout = _tx(slug + "-refund")
    pay.chain.accepted[payout] = (OTHER_ADDRESS, 200_000_000, STUB_DAA)
    return {"tx_hash": payout}


async def _stored(maker: async_sessionmaker[AsyncSession], refund_id: str) -> PayRefund:
    async with maker() as db:
        return (await db.execute(select(PayRefund).where(PayRefund.refund_id == refund_id))).scalar_one()


async def test_rate_is_captured_at_completion_and_exposed_to_merchant(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth, sid, rid = await _pending(pay, sessionmaker, "rate-capture")
    pay.oracle.rate = Decimal("0.23450000")
    done = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds/{rid}/confirm", json=_payout(pay, "rate-capture"), headers=auth
    )
    assert done.status_code == 200, done.text
    assert done.json()["refund_kas_usd_rate"] == "0.23450000"
    assert done.json()["refund_usd_value"] == "0.47"
    assert (await _stored(sessionmaker, rid)).refund_kas_usd_rate == Decimal("0.23450000")

    # Later market changes do not alter the recorded completion rate.
    pay.oracle.rate = Decimal("0.90000000")
    for path in (f"/v1/pay/orders/{sid}", f"/v1/pay/orders/{sid}/refunds"):
        response = await pay.client.get(path, headers=auth)
        assert response.status_code == 200, response.text
        refund = response.json()["refunds"][0]
        assert refund["refund_id"] == rid
        assert (refund["refund_kas_usd_rate"], refund["refund_usd_value"]) == ("0.23450000", "0.47")

    _, rows = await _export(pay, auth)
    order = next(row for row in rows if row["row_type"] == "order")
    refund_row = next(row for row in rows if row["row_type"] == "refund")
    assert order["refund_kas_usd_rate"] == order["refund_usd_value"] == ""
    assert (refund_row["refund_kas_usd_rate"], refund_row["refund_usd_value"]) == ("0.23450000", "0.47")


@pytest.mark.parametrize("failure", ["unavailable", "unexpected", "invalid"])
async def test_oracle_failure_still_completes_refund_with_null_fields(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    slug = "rate-fail-" + failure
    auth, sid, rid = await _pending(pay, sessionmaker, slug)
    if failure == "unavailable":
        pay.oracle.rate = None
    elif failure == "invalid":
        pay.oracle.rate = Decimal("NaN")
    else:

        async def broken() -> Decimal:
            raise RuntimeError("oracle failure")

        monkeypatch.setattr(pay.oracle, "get_rate", broken)
    with caplog.at_level(logging.WARNING):
        done = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds/{rid}/confirm", json=_payout(pay, slug), headers=auth
        )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    assert done.json()["refund_kas_usd_rate"] is None
    assert done.json()["refund_usd_value"] is None
    stored = await _stored(sessionmaker, rid)
    assert stored.status == "completed" and stored.refund_kas_usd_rate is None
    assert any(
        record.levelno == logging.WARNING and "KAS/USD rate unavailable for refund" in record.getMessage()
        for record in caplog.records
    )
    pay.oracle.rate = Decimal("0.50000000")
    detail = (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).json()
    assert detail["refunds"][0]["refund_kas_usd_rate"] is None
    assert detail["refunds"][0]["refund_usd_value"] is None
    _, rows = await _export(pay, auth)
    assert all(row["refund_kas_usd_rate"] == row["refund_usd_value"] == "" for row in rows)


@pytest.mark.parametrize(("asset", "chain"), [("USDC", "base"), ("USDT", "bnb")])
async def test_stablecoin_refund_value_uses_asset_amount(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], asset: str, chain: str
) -> None:
    auth, sid, rid = await _stable_refund(pay, sessionmaker, "rate-stable-" + asset.lower(), asset, chain)
    pay.oracle.rate = Decimal("0.30000000")
    done = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds/{rid}/confirm", json={"sandbox_simulate": True}, headers=auth
    )
    assert done.status_code == 200, done.text
    assert (done.json()["refund_kas_usd_rate"], done.json()["refund_usd_value"]) == ("0.30000000", "2.00")
    _, rows = await _export(pay, auth)
    refund = next(row for row in rows if row["row_type"] == "refund")
    assert (refund["refund_kas_usd_rate"], refund["refund_usd_value"]) == ("0.30000000", "2.00")


async def test_csv_appends_fields_and_leaves_orders_and_legacy_refunds_blank(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "rate-legacy")
    settled = await _settled(pay, merchant_id, auth, "rate-legacy-pay")
    sid = settled["session_id"]
    legacy = await _add_refund(sessionmaker, sid, asset="KAS", sompi=100_000_000, usd="0.13", tx="33" * 32)
    header, rows = await _export(pay, auth)
    previous = [
        *ORIGINAL_COLUMNS,
        "row_type",
        "refund_id",
        "refund_txid",
        "refund_kas",
        "refund_date_utc",
        "refund_asset",
        "refund_asset_amount",
    ]
    assert header == [
        *previous,
        "refund_kas_usd_rate",
        "refund_usd_value",
        "filing_currency",
        "kas_filing_rate_at_sale",
        "kas_filing_rate_at_refund",
    ]
    assert list(CSV_COLUMNS) == header
    assert [row["row_type"] for row in rows] == ["order", "refund"]
    assert None not in rows[0] and None not in rows[1]
    assert all(row["refund_kas_usd_rate"] == row["refund_usd_value"] == "" for row in rows)
    detail = (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).json()
    assert detail["refunds"][0]["refund_id"] == legacy
    assert detail["refunds"][0]["refund_kas_usd_rate"] is None
    assert detail["refunds"][0]["refund_usd_value"] is None


def test_refund_rate_migration_is_single_head_after_agent_listings() -> None:
    scripts = ScriptDirectory.from_config(alembic_config("postgresql+asyncpg://unused/unused"))
    assert scripts.get_heads() == ["0043_merchant_local_currency"]
    revision = scripts.get_revision("0042_refund_kas_usd_rate")
    assert revision is not None
    assert revision.down_revision == "0041_agent_listing_type"
