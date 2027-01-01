"""Orders and Bookkeeping CSV exports carry the currency the merchant priced the order in."""

# ruff: noqa: F811

import csv
import io
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import PayOrder
from app.pay_ops import CSV_COLUMNS, order_filing_fields
from tests.conftest import MERCHANT_ADDRESS
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401
from tests.test_pay_ops import _merchant
from tests.test_ron_currency import _feed


async def test_eur_priced_session_in_orders_and_bookkeeping_csv(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    slug = "eur-csv"
    merchant_id, auth = await _merchant(pay, sessionmaker, slug)
    updated = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "RON"}, headers=auth)
    assert updated.status_code == 200, updated.text
    pay.oracle.rate = Decimal("0.10")
    original = pay.app.state.http_client
    async with _feed([]) as client:
        pay.app.state.http_client = client
        try:
            created = await pay.client.post(
                "/v1/pay/sessions",
                json={
                    "merchant_id": merchant_id,
                    "fiat_amount": "5.00",
                    "fiat_currency": "EUR",
                    "settlement_asset": "KAS",
                    "settlement_chain": "kaspa",
                    "settlement_address": MERCHANT_ADDRESS,
                },
                headers=auth,
            )
        finally:
            pay.app.state.http_client = original
    assert created.status_code == 201, created.text
    body = created.json()
    sid = body["session_id"]
    confirmed = await pay.confirm(sid, {"txid": pay.pay(body, slug)})
    assert confirmed.status_code == 200, confirmed.text

    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == sid))).scalar_one()
    filing = order_filing_fields(order)

    # Orders downloads the unfiltered export; Bookkeeping sends a date range and an asset.
    exports: dict[str, dict[str, str]] = {
        "orders": {},
        "bookkeeping": {"from": "2020-01-01T00:00:00Z", "to": "2100-01-01T00:00:00Z", "asset": "ALL"},
    }
    for name, params in exports.items():
        response = await pay.client.get("/v1/pay/export.csv", params=params, headers=auth)
        assert response.status_code == 200, (name, response.text)
        header = next(csv.reader(io.StringIO(response.text)))
        assert header == list(CSV_COLUMNS), name
        assert header[6] == "gross_fiat_usd", name
        assert header[-3:] == ["filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund"]
        assert "usd_amount" not in header
        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert len(rows) == 1, name
        row = rows[0]
        assert row["session_id"] == sid
        assert (row["fiat_amount"], row["fiat_currency"]) == ("5.00", "EUR"), name
        assert row["gross_fiat_usd"] == "5.50", name
        assert row["filing_currency"] == "RON"
        assert row["kas_filing_rate_at_sale"] == filing["kas_filing_rate_at_sale"]
        assert row["kas_filing_rate_at_refund"] == ""

    # Orders created before the price currency was stored keep the USD values.
    async with sessionmaker.begin() as db:
        legacy = (await db.execute(select(PayOrder).where(PayOrder.session_id == sid))).scalar_one()
        legacy.price_currency = None
        legacy.fiat_amount = None
    for params in exports.values():
        response = await pay.client.get("/v1/pay/export.csv", params=params, headers=auth)
        row = next(csv.DictReader(io.StringIO(response.text)))
        assert (row["fiat_amount"], row["fiat_currency"]) == ("5.50", "USD")
