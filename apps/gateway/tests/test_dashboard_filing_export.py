"""Merchant JSON orders expose the same stored filing values as the bookkeeping CSV."""

# ruff: noqa: F811

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.fiat_fx import FX_CACHE_KEY
from app.models import PayOrder
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401
from tests.test_pay_csv_refund_rows import _export
from tests.test_pay_ops import _merchant, _settled
from tests.test_refund_kas_usd_rate import _payout


async def _eur_merchant(
    pay: PayHarness, maker: async_sessionmaker[AsyncSession], slug: str
) -> tuple[str, dict[str, str]]:
    merchant_id, auth = await _merchant(pay, maker, slug)
    updated = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "EUR"}, headers=auth)
    assert updated.status_code == 200, updated.text
    now = datetime.now(UTC)
    await pay.redis.set(
        FX_CACHE_KEY,
        json.dumps({"published": now.date().isoformat(), "fetched_at": now.isoformat(), "rates": {"USD": "1.25"}}),
    )
    pay.oracle.rate = Decimal("0.10")
    return merchant_id, auth


@pytest.mark.parametrize("refunded", [False, True])
async def test_eur_filing_values_match_bookkeeping_csv(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], refunded: bool
) -> None:
    slug = "eur-refunded" if refunded else "eur-settled"
    merchant_id, auth = await _eur_merchant(pay, sessionmaker, slug)
    settled = await _settled(pay, merchant_id, auth, slug + "-pay", order_id="ORD-EUR-1")
    sid = settled["session_id"]

    if refunded:
        created = await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "2"}, headers=auth)
        assert created.status_code == 201, created.text
        assert created.json()["kas_filing_rate_at_refund"] is None
        rid = created.json()["refund_id"]
        pay.oracle.rate = Decimal("0.125")
        done = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds/{rid}/confirm", json=_payout(pay, slug), headers=auth
        )
        assert done.status_code == 200, done.text
        assert done.json()["filing_currency"] == "EUR"
        assert done.json()["kas_filing_rate_at_refund"] == "0.10000000"

        pending = await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "1"}, headers=auth)
        assert pending.status_code == 201, pending.text

    # Later changes to the merchant setting and market rate must not change stored values.
    changed = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "GBP"}, headers=auth)
    assert changed.status_code == 200, changed.text
    pay.oracle.rate = Decimal("0.90")

    header, rows = await _export(pay, auth)
    assert len(header) == 49
    csv_order = next(row for row in rows if row["row_type"] == "order")
    expected_order = {
        "filing_currency": "EUR",
        "kas_filing_rate_at_sale": "0.08000000",
    }
    assert {key: csv_order[key] for key in expected_order} == expected_order
    assert csv_order["kas_filing_rate_at_refund"] == ""

    for path, key in (("/v1/pay/orders", "orders"), ("/v1/pay/export.json", "orders")):
        response = await pay.client.get(path, headers=auth)
        assert response.status_code == 200, response.text
        order = next(item for item in response.json()[key] if item["session_id"] == sid)
        assert {name: order[name] for name in expected_order} == expected_order

    detail_response = await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)
    assert detail_response.status_code == 200, detail_response.text
    detail = detail_response.json()
    assert {name: detail[name] for name in expected_order} == expected_order

    if not refunded:
        assert [row["row_type"] for row in rows] == ["order"]
        assert detail["refunds"] == []
        return

    csv_refunds = [row for row in rows if row["row_type"] == "refund"]
    assert len(csv_refunds) == 1
    assert csv_refunds[0]["filing_currency"] == "EUR"
    assert csv_refunds[0]["kas_filing_rate_at_sale"] == ""
    assert csv_refunds[0]["kas_filing_rate_at_refund"] == "0.10000000"

    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    refund_list = (await pay.client.get(f"/v1/pay/orders/{sid}/refunds", headers=auth)).json()
    for refunds in (detail["refunds"], exported["orders"][0]["refunds"], refund_list["refunds"]):
        completed = next(item for item in refunds if item["status"] == "completed")
        assert completed["filing_currency"] == csv_refunds[0]["filing_currency"]
        assert completed["kas_filing_rate_at_refund"] == csv_refunds[0]["kas_filing_rate_at_refund"]
        others = [item for item in refunds if item["status"] != "completed"]
        assert len(others) == 1
        assert others[0]["kas_filing_rate_at_refund"] is None


async def test_legacy_order_filing_values_remain_null(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "filing-legacy-json")
    settled = await _settled(pay, merchant_id, auth, "filing-legacy-json-pay")
    async with sessionmaker.begin() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == settled["session_id"]))).scalar_one()
        order.filing_currency = None
        order.kas_filing_rate_at_sale = None
    listed = await pay.client.get("/v1/pay/orders", headers=auth)
    assert listed.status_code == 200, listed.text
    item = listed.json()["orders"][0]
    assert item["filing_currency"] is None
    assert item["kas_filing_rate_at_sale"] is None
