"""Romanian lei pricing, filing settings, FX mapping and exports."""

# ruff: noqa: F811

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.fiat_fx import (
    ECB_DAILY_URL,
    FILING_CURRENCIES,
    FX_CACHE_KEY,
    currency_decimals,
    filing_rate,
    load_fx_table,
    usd_per_unit,
)
from app.models import Merchant, PayOrder
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401
from tests.test_pay_csv_refund_rows import _export
from tests.test_pay_ops import _merchant
from tests.test_refund_kas_usd_rate import _payout


def _xml() -> bytes:
    day = datetime.now(UTC).date().isoformat()
    return (
        "<gesmes:Envelope xmlns:gesmes='http://www.gesmes.org/xml/2002-08-01'>"
        f"<Cube><Cube time='{day}'>"
        "<Cube currency='USD' rate='1.10'/>"
        "<Cube currency='RON' rate='5.50'/>"
        "</Cube></Cube></gesmes:Envelope>"
    ).encode()


def _feed(calls: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=_xml())

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_ron_fx_mapping(pay: PayHarness) -> None:
    assert "RON" in FILING_CURRENCIES
    assert currency_decimals("RON") == 2
    calls: list[str] = []
    async with _feed(calls) as client:
        table = await load_fx_table(pay.redis, client)
        assert calls == [ECB_DAILY_URL]
        assert table.rates_per_eur["RON"] == Decimal("5.50")
        assert usd_per_unit(table.rates_per_eur, "RON") == Decimal("0.20000000")
        assert await filing_rate(pay.redis, client, Decimal("0.10"), "RON") == Decimal("0.50000000")
        await load_fx_table(pay.redis, client)
    assert len(calls) == 1
    cached = json.loads(await pay.redis.get(FX_CACHE_KEY))
    assert cached["rates"]["RON"] == "5.50"


async def test_ron_filing_settings(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    _, auth = await _merchant(pay, sessionmaker, "ron-filing")
    updated = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "ron"}, headers=auth)
    assert updated.status_code == 200, updated.text
    assert updated.json()["filing_currency"] == "RON"
    current = await pay.client.get("/v1/merchants/me", headers=auth)
    assert current.json()["filing_currency"] == "RON"
    async with sessionmaker() as db:
        currencies = (await db.execute(select(Merchant.filing_currency))).scalars().all()
    assert "RON" in currencies
    bad = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "PLN"}, headers=auth)
    assert bad.status_code == 422


@pytest.mark.parametrize("with_refund", [False, True])
async def test_ron_quote_through_exports(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], with_refund: bool
) -> None:
    slug = "ron-refund" if with_refund else "ron-sale"
    merchant_id, auth = await _merchant(pay, sessionmaker, slug)
    updated = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "RON"}, headers=auth)
    assert updated.status_code == 200, updated.text
    pay.oracle.rate = Decimal("0.10")

    calls: list[str] = []
    original = pay.app.state.http_client
    request = {
        "merchant_id": merchant_id,
        "fiat_amount": "50.25",
        "fiat_currency": "RON",
        "settlement_asset": "KAS",
        "settlement_chain": "kaspa",
        "settlement_address": MERCHANT_ADDRESS,
    }
    async with _feed(calls) as client:
        pay.app.state.http_client = client
        try:
            created = await pay.client.post("/v1/pay/sessions", json=request, headers=auth)
        finally:
            pay.app.state.http_client = original
    assert created.status_code == 201, created.text
    assert calls == [ECB_DAILY_URL]
    body = created.json()
    assert body["fiat_currency"] == "RON"
    assert body["fiat_amount"] == "50.25"
    assert body["usd_fiat_rate"] == "0.20000000"
    assert body["amount_usd"] == "10.05"
    assert body["filing_currency"] == "RON"
    assert body["rate_lock_seconds"] == 900
    locked = datetime.fromisoformat(body["rate_locked_at"].replace("Z", "+00:00"))
    expires = datetime.fromisoformat(body["rate_expires_at"].replace("Z", "+00:00"))
    assert (expires - locked).total_seconds() == 900

    invalid = await pay.client.post("/v1/pay/sessions", json={**request, "fiat_amount": "50.255"}, headers=auth)
    assert invalid.status_code == 422, invalid.text

    sid = body["session_id"]
    confirmed = await pay.confirm(sid, {"txid": pay.pay(body, slug)})
    assert confirmed.status_code == 200, confirmed.text
    receipt = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["fiat_currency"] == "RON"
    assert receipt.json()["fiat_amount"] == "50.25"

    if with_refund:
        refund = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "2", "recipient_address": OTHER_ADDRESS}, headers=auth
        )
        assert refund.status_code == 201, refund.text
        rid = refund.json()["refund_id"]
        pay.oracle.rate = Decimal("0.125")
        done = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds/{rid}/confirm", json=_payout(pay, slug), headers=auth
        )
        assert done.status_code == 200, done.text
        assert done.json()["filing_currency"] == "RON"
        assert done.json()["kas_filing_rate_at_refund"] == "0.62500000"

    changed = await pay.client.patch("/v1/merchants/me", json={"filing_currency": "USD"}, headers=auth)
    assert changed.status_code == 200, changed.text

    header, rows = await _export(pay, auth)
    assert header[-3:] == ["filing_currency", "kas_filing_rate_at_sale", "kas_filing_rate_at_refund"]
    order_row = next(row for row in rows if row["row_type"] == "order")
    assert order_row["filing_currency"] == "RON"
    assert order_row["kas_filing_rate_at_sale"] == "0.50000000"
    assert order_row["kas_filing_rate_at_refund"] == ""
    refund_rows = [row for row in rows if row["row_type"] == "refund"]
    if with_refund:
        assert len(refund_rows) == 1
        assert refund_rows[0]["filing_currency"] == "RON"
        assert refund_rows[0]["kas_filing_rate_at_sale"] == ""
        assert refund_rows[0]["kas_filing_rate_at_refund"] == "0.62500000"
    else:
        assert refund_rows == []

    for path in ("/v1/pay/orders", "/v1/pay/export.json"):
        response = await pay.client.get(path, headers=auth)
        assert response.status_code == 200, response.text
        item = next(o for o in response.json()["orders"] if o["session_id"] == sid)
        assert item["filing_currency"] == "RON"
        assert item["kas_filing_rate_at_sale"] == "0.50000000"

    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == sid))).scalar_one()
    assert order.price_currency == "RON"
    assert order.fiat_amount == Decimal("50.25")
