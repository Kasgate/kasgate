"""KasGate Pay CSV export: separate refund rows and exact KAS amounts."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import PayOrder, PayRefund, StablecoinSettlement
from app.pay_ops import CSV_COLUMNS, csv_refund_row, csv_row
from tests.conftest import OTHER_ADDRESS
from tests.test_pay_checkout import (  # noqa: F401  (pytest fixture)
    STUB_DAA,
    PayHarness,
    _tx,
    pay,
)
from tests.test_pay_ops import _merchant, _order_row, _settled

ORIGINAL_COLUMNS = [
    "timestamp_utc",
    "session_id",
    "order_id",
    "invoice_id",
    "reconciliation_status",
    "asset_rail",
    "gross_fiat_usd",
    "kas_amount",
    "kas_usd_spot_rate",
    "platform_fee_kas",
    "platform_fee_usd",
    "net_settlement_kas",
    "net_settlement_usd",
    "kas_tx_id",
    "settlement_tx_hash",
    "receipt_id",
    "refund_count",
    "refunded_kas",
    "refunded_usd",
    "refund_tx_hashes",
    "demo",
    "merchant_authenticated",
    "settlement_mode",
    "rail",
    "provider",
    "buyer_kas_txid",
    "swap_tx_hash",
    "merchant_stablecoin_tx_hash",
    "created_at",
    "confirmed_at",
    "fiat_amount",
    "fiat_currency",
    "settlement_asset",
    "settled_amount",
    "exchange_rate_snapshot",
    "kaspa_tx_hash",
    "bookkeeping_settlement_tx_hash",
]
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)


async def _export(pay: PayHarness, auth: dict[str, str]) -> tuple[list[str], list[dict[str, str]]]:
    response = await pay.client.get("/v1/pay/export.csv", headers=auth)
    assert response.status_code == 200, response.text
    header = next(csv.reader(io.StringIO(response.text)))
    return header, list(csv.DictReader(io.StringIO(response.text)))


def test_header_keeps_original_columns_and_appends_refund_columns() -> None:
    assert len(ORIGINAL_COLUMNS) == 37
    assert list(CSV_COLUMNS[:37]) == ORIGINAL_COLUMNS
    assert list(CSV_COLUMNS[37:]) == ["row_type", "refund_id", "refund_txid", "refund_kas", "refund_date_utc"]


async def test_order_without_refunds_exports_one_unchanged_order_row(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "csv-no-refund")
    settled = await _settled(pay, merchant_id, auth, "csv-no-refund-pay")
    sid = settled["session_id"]
    header, rows = await _export(pay, auth)
    assert header == [*ORIGINAL_COLUMNS, "row_type", "refund_id", "refund_txid", "refund_kas", "refund_date_utc"]
    assert len(rows) == 1
    row = rows[0]
    assert (row["session_id"], row["order_id"], row["invoice_id"]) == (sid, "ORD-1001", "INV-77")
    assert row["gross_fiat_usd"] == "12.50"
    order = await _order_row(sessionmaker, sid)
    assert order is not None
    whole, fraction = divmod(order.gross_sompi, 100_000_000)
    assert row["kas_amount"] == f"{whole}.{fraction:08d}"
    assert row["platform_fee_kas"] == settled["platform_fee_kas"]
    assert row["net_settlement_kas"] == row["settled_amount"] == settled["net_settlement_kas"]
    assert row["kas_tx_id"] == _tx("csv-no-refund-pay")
    assert (row["refund_count"], row["refunded_kas"], row["refunded_usd"], row["refund_tx_hashes"]) == (
        "0",
        "0.00000000",
        "0.00",
        "",
    )
    assert row["row_type"] == "order"
    assert all(row[c] == "" for c in CSV_COLUMNS[38:])

    # A pending refund has not moved funds, so it adds no refund row.
    pending = await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "1"}, headers=auth)
    assert pending.status_code == 201, pending.text
    _, after = await _export(pay, auth)
    assert [r["row_type"] for r in after] == ["order"]
    assert after[0]["refund_count"] == rows[0]["refund_count"]


@pytest.mark.parametrize("count", [1, 3])
async def test_each_completed_refund_is_a_linked_row(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], count: int
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, f"csv-refunds-{count}")
    settled = await _settled(pay, merchant_id, auth, f"csv-refunds-pay-{count}")
    sid = settled["session_id"]
    other = await _settled(pay, merchant_id, auth, f"csv-other-pay-{count}", order_id="ORD-2002")
    expected: list[tuple[str, str]] = []
    for i in range(count):
        created = await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "1"}, headers=auth)
        assert created.status_code == 201, created.text
        refund_id = created.json()["refund_id"]
        payout = _tx(f"csv-refund-{count}-{i}")
        pay.chain.accepted[payout] = (OTHER_ADDRESS, 100_000_000, STUB_DAA)
        done = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds/{refund_id}/confirm", json={"tx_hash": payout}, headers=auth
        )
        assert done.status_code == 200, done.text
        expected.append((refund_id, payout))

    _, rows = await _export(pay, auth)
    assert [(r["session_id"], r["row_type"]) for r in rows] == [
        (sid, "order"),
        *[(sid, "refund")] * count,
        (other["session_id"], "order"),
    ]
    order = rows[0]
    assert order["refund_count"] == str(count)
    assert order["refunded_kas"] == f"{count}.00000000"
    assert order["refund_tx_hashes"] == ";".join(tx for _, tx in expected)
    assert order["kas_tx_id"] == _tx(f"csv-refunds-pay-{count}")
    assert all(order[c] == "" for c in CSV_COLUMNS[38:])
    refunds = rows[1 : 1 + count]
    assert [(r["refund_id"], r["refund_txid"]) for r in refunds] == expected
    for refund in refunds:
        assert refund["order_id"] == "ORD-1001" and refund["invoice_id"] == "INV-77"
        assert refund["refund_kas"] == "1.00000000"
        assert refund["refund_tx_hashes"] == refund["kaspa_tx_hash"] == refund["refund_txid"]
        assert refund["refund_date_utc"] == refund["timestamp_utc"] and refund["refund_date_utc"].endswith("Z")
        assert refund["kas_amount"] == refund["gross_fiat_usd"] == refund["net_settlement_kas"] == ""
        assert refund["refunded_kas"] == ""

    # The JSON export keeps one entry per order.
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    assert len(exported["orders"]) == 2


def _order(sompi: int) -> PayOrder:
    return PayOrder(
        session_id="pay_" + "1" * 32,
        order_id="ORD-1001",
        invoice_id="INV-77",
        status="settled",
        reconciliation_status="reconciled",
        rail="kas:kaspa",
        settlement_asset="KAS",
        amount_usd=Decimal("1.00"),
        gross_sompi=sompi,
        kas_usd_rate=Decimal("0.10"),
        platform_fee_sompi=sompi,
        platform_fee_usd=Decimal("0.00"),
        net_settlement_sompi=sompi,
        net_settlement_usd=Decimal("1.00"),
        refund_count=0,
        refunded_sompi=sompi,
        refunded_usd=Decimal("0.00"),
        demo=False,
        merchant_authenticated=True,
        created_at=NOW,
        settled_at=NOW,
    )


def _refund(sompi: int) -> PayRefund:
    return PayRefund(
        refund_id="rfd_" + "2" * 32,
        status="completed",
        asset="KAS",
        refund_sompi=sompi,
        refund_usd=Decimal("0.00"),
        tx_hash="ab" * 32,
        settlement_mode="l1",
        created_at=NOW,
        completed_at=LATER,
    )


@pytest.mark.parametrize(
    ("sompi", "expected"),
    [
        (0, "0.00000000"),
        (1, "0.00000001"),
        (100_000_000, "1.00000000"),
        (123_456_789, "1.23456789"),
        (9_007_199_254_740_993, "90071992.54740993"),
        (2**63 - 1, "92233720368.54775807"),
    ],
)
def test_all_kas_columns_use_exact_eight_decimals(sompi: int, expected: str) -> None:
    order = _order(sompi)
    refund = _refund(sompi)
    row = dict(zip(CSV_COLUMNS, csv_row(order, []), strict=True))
    for column in ("kas_amount", "platform_fee_kas", "net_settlement_kas", "refunded_kas", "settled_amount"):
        assert row[column] == expected, column
    refund_values = csv_refund_row(order, refund)
    refund_row = dict(zip(CSV_COLUMNS, refund_values, strict=True))
    assert refund_row["refund_kas"] == expected
    assert refund_row["order_id"] == order.order_id
    assert refund_row["refund_txid"] == refund.tx_hash


def test_negative_kas_and_stablecoin_settlement_formatting() -> None:
    order = _order(1)
    order.refunded_sompi = 0
    order.net_settlement_sompi = -100_000_001
    row = dict(zip(CSV_COLUMNS, csv_row(order, []), strict=True))
    assert row["net_settlement_kas"] == row["settled_amount"] == "'-1.00000001"

    stable = StablecoinSettlement(
        status="finished",
        merchant_payout_usd=Decimal("10"),
        buyer_kas_txid="cd" * 32,
        merchant_stablecoin_tx_hash="ef" * 32,
        settled_at=NOW,
        oracle_kas_usd=Decimal("0.10"),
    )
    order.settlement_asset = "USDC"
    stable_row = dict(zip(CSV_COLUMNS, csv_row(order, [], stable), strict=True))
    assert stable_row["settled_amount"] == "10.000000"
    assert stable_row["kas_amount"] == "0.00000001"
