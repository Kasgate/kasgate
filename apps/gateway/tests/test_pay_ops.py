"""Wave 3 Track A: KasGate Pay merchant ops (orders, reconciliation, refunds, fees, exports; testnet-10 only)."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import asyncio
import csv
import hashlib
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import pay_ops, pay_orders
from app.bip340 import verify_schnorr
from app.models import PayOrder, PayRefund, WebhookEvent
from app.pay_checkout import shared_tx_lock_key, txid_lock_key
from app.pay_ops import BOOKKEEPING_COLUMNS, CSV_COLUMNS, _parse_ts, csv_safe, refund_receipt_digest, sandbox_refund_ref
from app.pay_orders import (
    LineItem,
    itemized_receipt_digest,
    line_items_total,
    platform_fee_sompi,
    receipt_id_for,
)
from app.x402_v2 import canonical_json
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, bearer, seed_endpoint
from tests.test_pay_checkout import (  # noqa: F401  (pytest fixture)
    EVM_ADDRESS,
    EVM_INPUT,
    STUB_DAA,
    PayHarness,
    _tx,
    pay,
    session_body,
)

LINES = [
    {"name": "Sticker pack", "sku": "STK-1", "quantity": 2, "unit_usd": "5.00"},
    {"name": "Shipping", "quantity": 1, "unit_usd": "2.50"},
]


PAY_EVENTS = [
    "pay.kas_confirmed",
    "pay.stablecoin_settled",
    "pay.reconciled",
    "pay.refund_created",
    "pay.refund_completed",
]


async def _merchant(
    pay: PayHarness, maker: async_sessionmaker[AsyncSession], slug: str, address: str = MERCHANT_ADDRESS
) -> tuple[str, dict[str, str]]:
    """A merchant with a webhook subscribed to every pay.* event (events are only queued for subscribers)."""
    seed = await seed_endpoint(maker, slug=slug, address=address)
    hook = await pay.client.post(
        "/v1/webhooks",
        json={"url": "https://hooks.example.com/pay", "event_types": PAY_EVENTS},
        headers=bearer(seed.api_key),
    )
    assert hook.status_code == 201, hook.text
    return str(seed.merchant_id), bearer(seed.api_key)


async def _order_session(pay: PayHarness, merchant_id: str, auth: dict[str, str], **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "merchant_id": merchant_id,
        "order_id": "ORD-1001",
        "invoice_id": "INV-77",
        "line_items": LINES,
        "customer_refund_address": OTHER_ADDRESS,
    }
    fields.update(overrides)
    return await pay.create(headers=auth, **fields)


async def _settled(pay: PayHarness, merchant_id: str, auth: dict[str, str], label: str, **kw: Any) -> dict[str, Any]:
    session = await _order_session(pay, merchant_id, auth, **kw)
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, label)})
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


async def _events(maker: async_sessionmaker[AsyncSession], merchant_id: str) -> list[str]:
    async with maker() as db:
        rows = await db.execute(
            select(WebhookEvent.event_type)
            .where(WebhookEvent.merchant_id == uuid.UUID(merchant_id))
            .order_by(WebhookEvent.created_at)
        )
        return [str(row) for row in rows.scalars()]


def _verify_signed(doc: dict[str, Any], digest: Any) -> bool:
    fields = {k: v for k, v in doc.items() if k != "signature"}
    return verify_schnorr(digest(fields), bytes.fromhex(doc["key_id"]), bytes.fromhex(doc["signature"]))


# ---------------------------------------------------------------- pure helpers


def test_platform_fee_is_0_75_percent_and_waived_below_the_0_2_kas_minimum() -> None:
    assert platform_fee_sompi(100 * 100_000_000) == 75_000_000
    assert platform_fee_sompi(100 * 100_000_000 + 1) == 75_000_001  # ceil
    assert platform_fee_sompi(5 * 100_000_000) == 0  # 0.0375 KAS < 0.2 KAS: waived, no fee output
    assert platform_fee_sompi(10_000_000) == 0
    with pytest.raises(ValueError):
        platform_fee_sompi(0)


def test_line_items_normalise_and_total() -> None:
    items = [LineItem.model_validate(item) for item in LINES]
    assert items[1].unit_usd == "2.50"
    assert line_items_total(items) == Decimal("12.50")
    assert receipt_id_for("pay_" + "a" * 32).startswith("rcpt_") and len(receipt_id_for("pay_" + "a" * 32)) == 37


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("=HYPERLINK(1)", "'=HYPERLINK(1)"),
        ("+1", "'+1"),
        ("-2", "'-2"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\tx", "'\tx"),
        ("\rx", "'\rx"),
        ("  =1+1", "'  =1+1"),
        ("\n@x", "'\n@x"),
        ("ORD-1", "ORD-1"),
        ("12.50", "12.50"),
        (None, ""),
    ],
)
def test_csv_cells_neutralise_formula_injection(raw: str | None, safe: str) -> None:
    assert csv_safe(raw) == safe


# ---------------------------------------------------------------- sessions and orders


async def test_session_carries_order_fields_rate_lock_fees_and_is_persisted(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-create")
    session = await _order_session(pay, merchant_id, auth)
    assert session["order_id"] == "ORD-1001" and session["invoice_id"] == "INV-77"
    assert session["line_items"][0] == {"name": "Sticker pack", "sku": "STK-1", "quantity": 2, "unit_usd": "5.00"}
    assert session["customer_refund_address"] == OTHER_ADDRESS
    assert session["status"] == "pending" and session["reconciliation_status"] == "pending"
    assert session["rate_lock_seconds"] == 900
    assert session["rate_locked_at"] == session["created_at"]
    assert session["receipt_id"] == receipt_id_for(session["session_id"])
    fee = platform_fee_sompi(session["quoted_sompi"])
    assert (
        session["platform_fee_sompi"]
        == fee
        == 75_000_000
        + (session["quoted_sompi"] * 75 % 10_000 > 0)
        + ((session["quoted_sompi"] - 10_000_000_000) * 75 // 10_000)
    )
    assert session["net_settlement_sompi"] == session["quoted_sompi"] - fee
    assert Decimal(session["platform_fee_usd"]) + Decimal(session["net_settlement_usd"]) == Decimal("12.50")
    response = await pay.client.get(f"/v1/pay/orders/{session['session_id']}", headers=auth)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    order = response.json()
    assert order["status"] == "pending" and order["reconciliation_status"] == "pending"
    assert order["refunds"] == [] and order["itemized_receipt"] is None
    assert order["receipt_id"] == session["receipt_id"]
    assert order["platform_fee_kas"] == session["platform_fee_kas"]


async def test_order_inputs_are_validated(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-validate")
    cases: list[tuple[dict[str, Any], str]] = [
        ({"line_items": [{"name": "x", "quantity": 1, "unit_usd": "1.00"}]}, "line_items_total_mismatch"),
        ({"line_items": [{"name": "x", "quantity": 1, "unit_usd": "0.125"}] * 100}, "invalid_request"),
        ({"line_items": [{"name": "x", "quantity": 1, "unit_usd": "0.12"}] * 101}, "invalid_request"),
        ({"customer_refund_address": "kaspa:qqnotvalid"}, "invalid_customer_refund_address"),
        ({"customer_refund_address": "0x1234"}, "invalid_customer_refund_address"),
        ({"order_id": "=cmd|' /C calc'!A0"}, "invalid_request"),
    ]
    for overrides, error in cases:
        body = session_body(merchant_id=merchant_id, **overrides)
        response = await pay.client.post("/v1/pay/sessions", json=body, headers=auth)
        assert (response.status_code, response.json()["error"]) == (422, error), overrides
    evm = await _order_session(pay, merchant_id, auth, customer_refund_address=EVM_INPUT, line_items=None)
    assert evm["customer_refund_address"] == EVM_ADDRESS


async def test_unauthenticated_sessions_are_never_persisted(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-anon")
    session = await pay.create(merchant_id=merchant_id, order_id="ANON-1")
    assert session["merchant_authenticated"] is False and session["order_id"] == "ANON-1"
    response = await pay.client.get(f"/v1/pay/orders/{session['session_id']}", headers=auth)
    assert (response.status_code, response.json()["error"]) == (404, "order_not_found")


async def test_kas_l1_confirm_reconciles_with_itemized_receipt_and_webhooks(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-kas")
    lookups: list[str] = []

    async def lookup(txid: str) -> str | None:
        lookups.append(txid)
        return OTHER_ADDRESS

    monkeypatch.setattr(pay.app.state, "pay_payer_lookup", lookup, raising=False)
    settled = await _settled(pay, merchant_id, auth, "ops-kas-pay")
    txid = _tx("ops-kas-pay")
    assert lookups == [txid]
    assert settled["reconciliation_status"] == "reconciled"
    assert settled["kas_tx_id"] == settled["settlement_tx_hash"] == txid
    assert settled["settlement_mode"] == "l1"
    assert settled["payer_address"] == OTHER_ADDRESS
    itemized = settled["itemized_receipt"]
    assert itemized["receipt_id"] == settled["receipt_id"] and itemized["order_id"] == "ORD-1001"
    assert itemized["kas_tx_id"] == txid and itemized["line_items"] == settled["line_items"]
    for key in ("gross_usd", "kas_amount", "kas_usd_rate", "platform_fee_kas", "net_settlement_kas", "issued_at_utc"):
        assert itemized[key] is not None, key
    assert _verify_signed(itemized, itemized_receipt_digest)
    order = (await pay.client.get(f"/v1/pay/orders/{settled['session_id']}", headers=auth)).json()
    assert order["status"] == "settled" and order["reconciliation_status"] == "reconciled"
    assert order["itemized_receipt"] == itemized and order["receipt_proof"] == settled["receipt"]
    assert order["payer_address"] == OTHER_ADDRESS
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed", "pay.reconciled"]


async def test_payer_lookup_failure_never_breaks_settlement(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-payer-fail")

    async def broken(txid: str) -> str | None:
        raise RuntimeError("api down")

    monkeypatch.setattr(pay.app.state, "pay_payer_lookup", broken, raising=False)
    settled = await _settled(pay, merchant_id, auth, "ops-payer-fail")
    assert settled["status"] == "settled" and settled["payer_address"] is None


async def test_demo_stablecoin_rail_refuses_a_txid_and_is_sandbox_settled(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    # Wave 4C: no stablecoin session is ever paid to the treasury. A demo stablecoin session is a TN10 sandbox
    # simulation only (live usdc:base checkout is the non-custodial swap flow, see test_wave4c_pay_wiring.py).
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-usdc")
    session = await _order_session(
        pay,
        merchant_id,
        auth,
        demo=True,
        settlement_asset="USDC",
        settlement_chain="base",
        settlement_address=EVM_INPUT,
    )
    refused = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "ops-usdc-pay")})
    assert (refused.status_code, refused.json()["error"]) == (422, "stablecoin_sandbox_only")
    assert pay.chain.calls == [] and await _events(sessionmaker, merchant_id) == []
    settled = (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).json()
    assert settled["status"] == "settled" and settled["reconciliation_status"] == "reconciled"
    assert settled["kas_tx_id"] is None and settled["settlement_mode"] == "tn10_sandbox"
    assert settled["settlement_tx_hash"] == settled["payout"]["payout_tx_ref"]
    assert await _events(sessionmaker, merchant_id) == ["pay.stablecoin_settled", "pay.reconciled"]


async def test_demo_simulation_is_tagged_tn10_sandbox(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-demo")
    session = await _order_session(pay, merchant_id, auth, demo=True)
    settled = (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).json()
    assert settled["settlement_mode"] == "tn10_sandbox" and settled["kas_tx_id"] is None
    assert settled["reconciliation_status"] == "reconciled"
    assert _verify_signed(settled["itemized_receipt"], itemized_receipt_digest)


async def test_orders_are_scoped_listed_filtered_and_summarised(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-list")
    other_id, other_auth = await _merchant(pay, sessionmaker, "ops-list-other", OTHER_ADDRESS)
    settled = await _settled(pay, merchant_id, auth, "ops-list-1")
    pending = await _order_session(pay, merchant_id, auth, order_id="ORD-2")
    foreign = await _order_session(pay, other_id, other_auth, order_id="ORD-X")
    response = await pay.client.get(f"/v1/pay/orders/{foreign['session_id']}", headers=auth)
    assert (response.status_code, response.json()["error"]) == (404, "order_not_found")
    assert (await pay.client.get("/v1/pay/orders")).status_code == 401
    data = (await pay.client.get("/v1/pay/orders", headers=auth)).json()
    assert data["total"] == 2
    assert {o["session_id"] for o in data["orders"]} == {settled["session_id"], pending["session_id"]}
    assert data["summary"]["order_count"] == 2
    assert data["summary"]["gross_usd"] == "25.00"
    assert data["summary"]["by_reconciliation_status"] == {"reconciled": 1, "pending": 1}
    reconciled = (await pay.client.get("/v1/pay/orders?status=reconciled", headers=auth)).json()
    assert [o["session_id"] for o in reconciled["orders"]] == [settled["session_id"]]
    by_order = (await pay.client.get("/v1/pay/orders?order_id=ORD-2", headers=auth)).json()
    assert [o["session_id"] for o in by_order["orders"]] == [pending["session_id"]]
    future = (await pay.client.get("/v1/pay/orders?from_ts=2999-01-01T00:00:00Z", headers=auth)).json()
    assert future["total"] == 0 and future["orders"] == []
    page = (await pay.client.get("/v1/pay/orders?limit=1&offset=1", headers=auth)).json()
    assert len(page["orders"]) == 1 and page["total"] == 2
    bad = await pay.client.get("/v1/pay/orders?from_ts=yesterday", headers=auth)
    assert bad.status_code == 422
    assert (await pay.client.get("/v1/pay/orders?status=bogus", headers=auth)).status_code == 422


# ---------------------------------------------------------------- refunds


async def test_kas_refund_lifecycle_verifies_on_l1_and_mints_a_receipt(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-refund")
    settled = await _settled(pay, merchant_id, auth, "ops-refund-pay")
    sid = settled["session_id"]
    response = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "10", "reason": "damaged"}, headers=auth
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    refund = response.json()
    rid = refund["refund_id"]
    assert rid.startswith("rfd_") and refund["status"] == "awaiting_payout"
    assert refund["session_id"] == sid and refund["order_id"] == "ORD-1001"
    assert refund["original_receipt_id"] == settled["receipt_id"]
    assert refund["asset"] == "KAS" and refund["refund_kas"] == "10.00000000"
    assert refund["refund_sompi"] == 1_000_000_000 and refund["refund_usd"] == "1.25"
    assert refund["recipient_address"] == OTHER_ADDRESS
    assert refund["memo"] == f"kasgate:v1:pay-refund:{rid}"
    assert refund["payout_uri"] == f"{OTHER_ADDRESS}?amount=10.00000000&message=kasgate:v1:pay-refund:{rid}"
    assert refund["payout_uri"].count("kaspatest:") == 1
    confirm_url = f"/v1/pay/orders/{sid}/refunds/{rid}/confirm"
    response = await pay.client.post(confirm_url, json={"sandbox_simulate": True}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (422, "sandbox_not_allowed")
    stale = _tx("ops-refund-stale")
    pay.chain.accepted[stale] = (OTHER_ADDRESS, 1_000_000_000, STUB_DAA - 1)
    response = await pay.client.post(confirm_url, json={"tx_hash": stale}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (402, "l1_tx_predates_refund")
    short = _tx("ops-refund-short")
    pay.chain.accepted[short] = (OTHER_ADDRESS, 999_999_999, STUB_DAA)
    response = await pay.client.post(confirm_url, json={"tx_hash": short}, headers=auth)
    assert response.status_code == 402
    payout = _tx("ops-refund-payout")
    pay.chain.accepted[payout] = (OTHER_ADDRESS, 1_000_000_000, STUB_DAA + 5)
    response = await pay.client.post(confirm_url, json={"tx_hash": payout.upper()}, headers=auth)
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["status"] == "completed" and done["tx_hash"] == payout and done["settlement_mode"] == "l1"
    receipt = done["refund_receipt"]
    assert receipt["tx_hash"] == payout and receipt["original_receipt_id"] == settled["receipt_id"]
    assert _verify_signed(receipt, refund_receipt_digest)
    response = await pay.client.post(confirm_url, json={"tx_hash": payout}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (409, "refund_already_completed")
    order = (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).json()
    assert order["refund_count"] == 1 and order["refunded_kas"] == "10.00000000" and order["refunded_usd"] == "1.25"
    assert [r["refund_id"] for r in order["refunds"]] == [rid]
    listed = (await pay.client.get(f"/v1/pay/orders/{sid}/refunds", headers=auth)).json()
    assert [r["status"] for r in listed["refunds"]] == ["completed"]
    events = await _events(sessionmaker, merchant_id)
    assert events[-2:] == ["pay.refund_created", "pay.refund_completed"]


async def test_refund_tx_hash_replay_is_refused_before_verification(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-replay")
    settled = await _settled(pay, merchant_id, auth, "ops-replay-pay")
    sid = settled["session_id"]
    first = (await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_usd": "1.00"}, headers=auth)).json()
    second = (await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_usd": "1.00"}, headers=auth)).json()
    payout = _tx("ops-replay-payout")
    pay.chain.accepted[payout] = (OTHER_ADDRESS, 10**10, STUB_DAA)
    url = f"/v1/pay/orders/{sid}/refunds/{{}}/confirm"
    assert (
        await pay.client.post(url.format(first["refund_id"]), json={"tx_hash": payout}, headers=auth)
    ).status_code == 200
    calls = len(pay.chain.calls)
    for txid in (payout, _tx("ops-replay-pay")):  # another refund's payout, the order's own payment
        response = await pay.client.post(url.format(second["refund_id"]), json={"tx_hash": txid}, headers=auth)
        assert (response.status_code, response.json()["error"]) == (409, "tx_hash_already_used")
    assert len(pay.chain.calls) == calls  # refused before any L1 verification
    async with sessionmaker() as db:
        refund = (await db.execute(select(PayRefund).where(PayRefund.refund_id == second["refund_id"]))).scalar_one()
        assert refund.status == "awaiting_payout" and refund.tx_hash is None


async def test_refund_txid_is_locked_in_redis_before_verifying(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-lock")
    settled = await _settled(pay, merchant_id, auth, "ops-lock-pay")
    sid = settled["session_id"]
    refund = (await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={}, headers=auth)).json()
    payout = _tx("ops-lock-payout")
    pay.chain.accepted[payout] = (OTHER_ADDRESS, refund["refund_sompi"], STUB_DAA)
    pay.chain.locked_at_call.clear()
    url = f"/v1/pay/orders/{sid}/refunds/{refund['refund_id']}/confirm"
    response = await pay.client.post(url, json={"tx_hash": payout}, headers=auth)
    assert response.status_code == 200, response.text
    assert pay.chain.locked_at_call == [(True, True)]


async def test_refund_amounts_are_capped_by_remaining_under_a_row_lock(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-cap")
    settled = await _settled(pay, merchant_id, auth, "ops-cap-pay")
    url = f"/v1/pay/orders/{settled['session_id']}/refunds"
    for body, error in [
        ({"amount_usd": "12.51"}, "refund_exceeds_remaining"),
        ({"amount_kas": "1000"}, "refund_exceeds_remaining"),
        ({"amount_kas": "0"}, "invalid_refund_amount"),
        ({"amount_kas": "1", "amount_usd": "1"}, "invalid_request"),
        ({"amount_kas": "1.123456789"}, "invalid_request"),
        ({"recipient_address": "kaspa:qqbad"}, "invalid_recipient_address"),
        ({"asset": "USDC"}, "recipient_address_required"),
        ({"asset": "BTC"}, "invalid_request"),
    ]:
        response = await pay.client.post(url, json=body, headers=auth)
        assert (response.status_code, response.json()["error"]) == (422, error), body
    results = await asyncio.gather(*(pay.client.post(url, json={}, headers=auth) for _ in range(3)))
    assert sorted(r.status_code for r in results) == [201, 422, 422]
    full = next(r.json() for r in results if r.status_code == 201)
    assert full["refund_sompi"] == settled["quoted_sompi"] and full["refund_usd"] == "12.50"


async def test_refunds_need_a_settled_order_of_the_caller(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-unsettled")
    _other_id, other_auth = await _merchant(pay, sessionmaker, "ops-unsettled-other", OTHER_ADDRESS)
    pending = await _order_session(pay, merchant_id, auth)
    url = f"/v1/pay/orders/{pending['session_id']}/refunds"
    response = await pay.client.post(url, json={}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (409, "order_not_settled")
    response = await pay.client.post(url, json={}, headers=other_auth)
    assert (response.status_code, response.json()["error"]) == (404, "order_not_found")
    assert (await pay.client.post(url, json={})).status_code == 401
    response = await pay.client.post(url + "/rfd_" + "0" * 32 + "/confirm", json={"tx_hash": "0" * 64}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (404, "refund_not_found")


async def test_stablecoin_refunds_are_sandbox_only(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-stable-refund")
    # Wave 4C: a usdc:base order exists here only as a TN10 demo (no custodial stablecoin deposit any more).
    session = await _order_session(
        pay,
        merchant_id,
        auth,
        demo=True,
        settlement_asset="USDC",
        settlement_chain="base",
        settlement_address=EVM_ADDRESS,
        customer_refund_address=EVM_INPUT,
    )
    simulated = await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    assert simulated.status_code == 200, simulated.text
    settled = simulated.json()
    sid = settled["session_id"]
    response = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds", json={"asset": "USDC", "amount_usd": "2.00"}, headers=auth
    )
    assert response.status_code == 201, response.text
    refund = response.json()
    assert refund["chain"] == "base" and refund["recipient_address"] == EVM_ADDRESS
    assert refund["payout_uri"] == f"usdc:base:{EVM_ADDRESS}?amount=2.00&message={refund['memo']}"
    url = f"/v1/pay/orders/{sid}/refunds/{refund['refund_id']}/confirm"
    response = await pay.client.post(url, json={"tx_hash": "ab" * 32}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (422, "stablecoin_refund_unverifiable")
    response = await pay.client.post(url, json={"sandbox_simulate": True}, headers=auth)
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["settlement_mode"] == "tn10_sandbox" and done["tx_hash"] == sandbox_refund_ref(refund["refund_id"])
    assert _verify_signed(done["refund_receipt"], refund_receipt_digest)


async def test_demo_kas_refund_can_be_simulated(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-demo-refund")
    session = await _order_session(pay, merchant_id, auth, demo=True)
    await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    sid = session["session_id"]
    refund = (await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={}, headers=auth)).json()
    url = f"/v1/pay/orders/{sid}/refunds/{refund['refund_id']}/confirm"
    done = (await pay.client.post(url, json={"sandbox_simulate": True}, headers=auth)).json()
    assert done["status"] == "completed" and done["settlement_mode"] == "tn10_sandbox"


# ---------------------------------------------------------------- exports


async def test_csv_and_json_exports(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-export")
    settled = await _settled(pay, merchant_id, auth, "ops-export-pay")
    sid = settled["session_id"]
    refund = (await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "5"}, headers=auth)).json()
    payout = _tx("ops-export-payout")
    pay.chain.accepted[payout] = (OTHER_ADDRESS, 500_000_000, STUB_DAA)
    url = f"/v1/pay/orders/{sid}/refunds/{refund['refund_id']}/confirm"
    assert (await pay.client.post(url, json={"tx_hash": payout}, headers=auth)).status_code == 200
    response = await pay.client.get("/v1/pay/export.csv", headers=auth)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == 'attachment; filename="kasgate-pay-orders.csv"'
    assert response.headers["content-type"].startswith("text/csv")
    assert response.text.startswith(",".join(CSV_COLUMNS) + "\r\n")
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert [r["row_type"] for r in rows] == ["order", "refund"]
    row = rows[0]
    assert row["session_id"] == sid and row["order_id"] == "ORD-1001" and row["invoice_id"] == "INV-77"
    assert row["reconciliation_status"] == "reconciled" and row["asset_rail"] == "kas:kaspa"
    assert row["gross_fiat_usd"] == "12.50" and row["kas_usd_spot_rate"] == settled["kas_usd_rate"]
    assert row["platform_fee_kas"] == settled["platform_fee_kas"]
    assert row["net_settlement_kas"] == settled["net_settlement_kas"]
    assert row["kas_tx_id"] == row["settlement_tx_hash"] == _tx("ops-export-pay")
    assert row["receipt_id"] == settled["receipt_id"]
    assert (row["refund_count"], row["refunded_kas"], row["refund_tx_hashes"]) == ("1", "5.00000000", payout)
    assert row["timestamp_utc"].endswith("Z")
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    assert exported["network"] == "kaspa:testnet-10" and exported["exported_at_utc"].endswith("Z")
    assert exported["summary"]["order_count"] == 1 and exported["summary"]["refunded_kas"] == "5.00000000"
    assert [r["tx_hash"] for r in exported["orders"][0]["refunds"]] == [payout]
    other_id, other_auth = await _merchant(pay, sessionmaker, "ops-export-other", OTHER_ADDRESS)
    assert other_id != merchant_id
    empty = await pay.client.get("/v1/pay/export.csv", headers=other_auth)
    assert empty.text == ",".join(CSV_COLUMNS) + "\r\n"
    assert (await pay.client.get("/v1/pay/export.json")).status_code == 401


async def test_order_rows_match_the_settled_session(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-row")
    settled = await _settled(pay, merchant_id, auth, "ops-row-pay")
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == settled["session_id"]))).scalar_one()
    assert order.gross_sompi == settled["quoted_sompi"]
    assert order.platform_fee_sompi + order.net_settlement_sompi == order.gross_sompi
    assert order.receipt_id == settled["receipt_id"] and order.kas_tx_id == settled["kas_tx_id"]
    assert order.settlement_address == MERCHANT_ADDRESS


# ---------------------------------------------------------------- Round 2: settled auto.js sessions are persisted


async def _order_row(maker: async_sessionmaker[AsyncSession], session_id: str) -> PayOrder | None:
    async with maker() as db:
        return (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one_or_none()


async def test_settled_unauthenticated_checkout_of_a_registered_merchant_is_persisted(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-autojs")
    session = await pay.create(merchant_id=merchant_id, order_id="AUTO-1", invoice_id="INV-A")  # auto.js: no API key
    sid = session["session_id"]
    assert session["merchant_authenticated"] is False
    assert await _order_row(sessionmaker, sid) is None  # pending + unauthenticated stays Redis-only
    assert (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).status_code == 404

    settled = (await pay.confirm(sid, {"txid": pay.pay(session, "ops-autojs-pay")})).json()
    assert settled["status"] == "settled"
    row = await _order_row(sessionmaker, sid)
    assert row is not None and row.merchant_authenticated is False and row.merchant_id == uuid.UUID(merchant_id)
    order = (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).json()
    assert order["status"] == "settled" and order["merchant_authenticated"] is False
    assert order["itemized_receipt"]["merchant_authenticated"] is False
    listing = (await pay.client.get("/v1/pay/orders", headers=auth)).json()
    assert [o["session_id"] for o in listing["orders"]] == [sid] and listing["total"] == 1
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed", "pay.reconciled"]
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    assert [o["session_id"] for o in exported["orders"]] == [sid]
    assert sid in (await pay.client.get("/v1/pay/export.csv", headers=auth)).text
    refund = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds", json={"amount_kas": "1", "recipient_address": OTHER_ADDRESS}, headers=auth
    )
    assert refund.status_code == 201, refund.text


async def test_authenticated_sessions_record_merchant_authenticated_true(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-auth-flag")
    session = await _order_session(pay, merchant_id, auth)
    pending = await _order_row(sessionmaker, session["session_id"])
    assert pending is not None and pending.merchant_authenticated is True
    settled = await _settled(pay, merchant_id, auth, "ops-auth-flag-pay")
    assert settled["itemized_receipt"]["merchant_authenticated"] is True
    order = (await pay.client.get(f"/v1/pay/orders/{settled['session_id']}", headers=auth)).json()
    assert order["merchant_authenticated"] is True


async def _assert_not_in_books(
    pay: PayHarness,
    maker: async_sessionmaker[AsyncSession],
    merchant_id: str,
    auth: dict[str, str],
    session_id: str,
) -> None:
    """The session settled in Redis only: no row, nothing in orders / exports, and the merchant got no webhook."""
    assert await _order_row(maker, session_id) is None
    assert (await pay.client.get(f"/v1/pay/orders/{session_id}", headers=auth)).status_code == 404
    listing = (await pay.client.get("/v1/pay/orders", headers=auth)).json()
    assert listing["total"] == 0 and listing["orders"] == [] and listing["summary"]["gross_usd"] == "0.00"
    assert session_id not in (await pay.client.get("/v1/pay/export.csv", headers=auth)).text
    assert (await pay.client.get("/v1/pay/export.json", headers=auth)).json()["orders"] == []
    assert await _events(maker, merchant_id) == []


async def test_unauthenticated_demo_sandbox_checkout_never_touches_a_merchants_books(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """M1: merchant_id is public (auto.js embeds), so a keyless demo settle must not inject orders or webhooks."""
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-autojs-demo")
    session = await pay.create(merchant_id=merchant_id, demo=True)
    settled = (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).json()
    assert settled["status"] == "settled" and settled["settlement_mode"] == "tn10_sandbox"
    stored = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert stored["status"] == "settled"  # the public demo flow still works from Redis
    await _assert_not_in_books(pay, sessionmaker, merchant_id, auth, session["session_id"])


async def test_unauthenticated_l1_kas_paying_an_attackers_address_is_not_persisted(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-attacker-addr")
    session = await pay.create(
        merchant_id=merchant_id, settlement_address=OTHER_ADDRESS, customer_refund_address=OTHER_ADDRESS
    )
    assert session["settlement_address"] == OTHER_ADDRESS != MERCHANT_ADDRESS
    settled = (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "ops-attacker-pay")})).json()
    assert settled["status"] == "settled" and settled["settlement_mode"] == "l1"
    await _assert_not_in_books(pay, sessionmaker, merchant_id, auth, session["session_id"])


async def test_unauthenticated_stablecoin_checkout_is_refused_and_never_reaches_the_books(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    # Wave 4C: a live stablecoin checkout opens a swap order on the merchant's books, so it needs the merchant's key;
    # an unauthenticated one is refused before anything is persisted (and a demo one is never persisted).
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-anon-usdc")
    body = session_body(
        merchant_id=merchant_id,
        settlement_asset="USDC",
        settlement_chain="base",
        settlement_address=EVM_INPUT,
        buyer_refund_address=OTHER_ADDRESS,
    )
    refused = await pay.client.post("/v1/pay/sessions", json=body)
    assert (refused.status_code, refused.json()["error"]) == (401, "merchant_auth_required")
    session = await pay.create(
        merchant_id=merchant_id,
        demo=True,
        settlement_asset="USDC",
        settlement_chain="base",
        settlement_address=EVM_INPUT,
    )
    settled = (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).json()
    assert settled["status"] == "settled" and settled["settlement_asset"] == "USDC"
    await _assert_not_in_books(pay, sessionmaker, merchant_id, auth, session["session_id"])


async def test_unauthenticated_l1_kas_to_the_merchants_own_address_is_labelled_in_every_export(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-anon-own")
    session = await pay.create(merchant_id=merchant_id, settlement_address=MERCHANT_ADDRESS)
    sid = session["session_id"]
    assert (await pay.confirm(sid, {"txid": pay.pay(session, "ops-anon-own-pay")})).status_code == 200
    row = await _order_row(sessionmaker, sid)
    assert row is not None and row.merchant_authenticated is False and row.demo is False
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed", "pay.reconciled"]
    csv_rows = list(csv.DictReader(io.StringIO((await pay.client.get("/v1/pay/export.csv", headers=auth)).text)))
    assert [r["session_id"] for r in csv_rows] == [sid]
    assert (csv_rows[0]["demo"], csv_rows[0]["merchant_authenticated"], csv_rows[0]["settlement_mode"]) == (
        "false",
        "false",
        "l1",
    )
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    assert exported["orders"][0]["merchant_authenticated"] is False


async def test_authenticated_demo_orders_stay_visible_and_labelled(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-auth-demo")
    session = await _order_session(pay, merchant_id, auth, demo=True)
    sid = session["session_id"]
    assert (await pay.confirm(sid, {"sandbox_simulate": True})).status_code == 200
    row = await _order_row(sessionmaker, sid)
    assert row is not None and row.demo is True and row.merchant_authenticated is True
    listing = (await pay.client.get("/v1/pay/orders", headers=auth)).json()
    assert [(o["session_id"], o["demo"], o["settlement_mode"]) for o in listing["orders"]] == [
        (sid, True, "tn10_sandbox")
    ]
    csv_rows = list(csv.DictReader(io.StringIO((await pay.client.get("/v1/pay/export.csv", headers=auth)).text)))
    assert [(r["session_id"], r["demo"], r["merchant_authenticated"], r["settlement_mode"]) for r in csv_rows] == [
        (sid, "true", "true", "tn10_sandbox")
    ]
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    assert [(o["session_id"], o["demo"]) for o in exported["orders"]] == [(sid, True)]


def test_csv_appends_demo_authentication_and_settlement_mode_after_the_original_columns() -> None:
    assert CSV_COLUMNS[19] == "refund_tx_hashes"
    assert CSV_COLUMNS[20:23] == ("demo", "merchant_authenticated", "settlement_mode")
    assert CSV_COLUMNS[23:28] == ("rail", "provider", "buyer_kas_txid", "swap_tx_hash", "merchant_stablecoin_tx_hash")
    assert CSV_COLUMNS[28:37] == BOOKKEEPING_COLUMNS  # Pay v2 bookkeeping columns are appended after these
    assert CSV_COLUMNS[37:] == (
        "row_type",
        "refund_id",
        "refund_txid",
        "refund_kas",
        "refund_date_utc",
        "refund_asset",
        "refund_asset_amount",
        "refund_kas_usd_rate",
        "refund_usd_value",
        "filing_currency",
        "kas_filing_rate_at_sale",
        "kas_filing_rate_at_refund",
    )
    assert len(CSV_COLUMNS) == 49


@pytest.mark.parametrize("path", ["/v1/pay/orders", "/v1/pay/export.csv", "/v1/pay/export.json"])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("from_ts", "0001-01-01T00:00:00+05:00"),
        ("to_ts", "9999-12-31T23:59:59-05:00"),
        ("from_ts", "1960-01-01"),
    ],
)
async def test_out_of_range_timestamps_are_422_not_500(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], path: str, name: str, value: str
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "ops-ts-range")
    response = await pay.client.get(path, params={name: value}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (422, "invalid_request")


async def test_unregistered_merchant_ids_settle_without_touching_pay_orders(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("database down")

    monkeypatch.setattr(pay_orders, "_write_order", broken)  # never reached: nothing to persist
    session = await pay.create(merchant_id="acme-shop")
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "ops-unreg-string")})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "settled"
    assert await _order_row(sessionmaker, session["session_id"]) is None
    monkeypatch.undo()
    # a UUID that is not a registered merchant is checked against `merchants` in the write transaction: no row
    for label, demo in (("ops-unreg-uuid", False), ("ops-unreg-uuid-demo", True)):
        session = await pay.create(merchant_id=str(uuid.uuid4()), demo=demo)
        body = {"sandbox_simulate": True} if demo else {"txid": pay.pay(session, label)}
        response = await pay.confirm(session["session_id"], body)
        assert response.status_code == 200 and response.json()["status"] == "settled", response.text
        assert await _order_row(sessionmaker, session["session_id"]) is None


# ---------------------------------------------------------------- Round 2: no silent settle-time persistence loss


async def test_persistence_failure_returns_503_and_never_marks_redis_settled(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-persist-fail")
    session = await pay.create(merchant_id=merchant_id)  # registered merchant, no API key (auto.js)
    sid, txid = session["session_id"], pay.pay(session, "ops-persist-fail-pay")
    real_write = pay_orders._write_order
    attempts: list[str] = []

    async def failing(*args: Any, **kwargs: Any) -> bool:
        attempts.append("write")
        raise RuntimeError("postgres is down")

    monkeypatch.setattr(pay_orders, "_write_order", failing)
    monkeypatch.setattr(pay_orders, "PERSIST_RETRY_DELAY_SECONDS", 0)
    response = await pay.confirm(sid, {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (503, "service_unavailable")
    assert len(attempts) == pay_orders.PERSIST_ATTEMPTS == 2  # one brief retry
    stored = (await pay.client.get(f"/v1/pay/sessions/{sid}")).json()
    assert stored["status"] == "pending" and stored["receipt"] is None  # Redis never claims settled
    assert await pay.redis.get(txid_lock_key(txid)) is None and await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(f"kasgate:receipt:{txid}") is None
    assert await _order_row(sessionmaker, sid) is None and await _events(sessionmaker, merchant_id) == []

    monkeypatch.setattr(pay_orders, "_write_order", real_write)  # the buyer's retry settles cleanly
    retry = await pay.confirm(sid, {"txid": txid})
    assert retry.status_code == 200, retry.text
    assert retry.json()["status"] == "settled"
    assert (await _order_row(sessionmaker, sid)) is not None
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed", "pay.reconciled"]
    assert (await pay.client.get(f"/v1/pay/sessions/{sid}")).json()["status"] == "settled"


async def test_a_transient_persistence_error_is_retried_once(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-persist-retry")
    session = await _order_session(pay, merchant_id, auth, demo=True)
    real_write = pay_orders._write_order
    calls: list[int] = []

    async def flaky(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("connection reset")
        return await real_write(*args, **kwargs)

    monkeypatch.setattr(pay_orders, "_write_order", flaky)
    monkeypatch.setattr(pay_orders, "PERSIST_RETRY_DELAY_SECONDS", 0)
    response = await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    assert response.status_code == 200 and len(calls) == 2
    assert await _order_row(sessionmaker, session["session_id"]) is not None


# ---------------------------------------------------------------- Round 2: merchant identity is signed


async def test_itemized_receipt_binds_merchant_identity_and_settlement_receipt(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-bind")
    authed = await _settled(pay, merchant_id, auth, "ops-bind-auth")
    anon_session = await pay.create(merchant_id=merchant_id)
    anon = (await pay.confirm(anon_session["session_id"], {"txid": pay.pay(anon_session, "ops-bind-anon")})).json()
    for settled, flag in ((authed, True), (anon, False)):
        receipt = settled["itemized_receipt"]
        assert receipt["merchant_id"] == merchant_id and receipt["merchant_authenticated"] is flag
        assert receipt["deposit_address"] == settled["deposit_address"]
        assert receipt["rate_expires_at"] == settled["rate_expires_at"] and receipt["rate_lock_seconds"] == 900
        expected = hashlib.sha256(canonical_json(settled["receipt"]).encode("utf-8")).hexdigest()
        assert receipt["settlement_receipt_sha256"] == expected
        assert _verify_signed(receipt, itemized_receipt_digest)
        for field, forged in (
            ("merchant_id", str(uuid.uuid4())),
            ("merchant_authenticated", not flag),
            ("deposit_address", OTHER_ADDRESS),
            ("rate_expires_at", "2030-01-01T00:00:00Z"),
            ("rate_lock_seconds", 1),
            ("settlement_receipt_sha256", "0" * 64),
        ):
            assert not _verify_signed({**receipt, field: forged}, itemized_receipt_digest), field
    assert authed["itemized_receipt"]["signature"] != anon["itemized_receipt"]["signature"]


# ---------------------------------------------------------------- Round 2: export truncation


async def test_exports_report_truncation(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-trunc")
    for index in range(3):
        await _settled(pay, merchant_id, auth, f"ops-trunc-pay-{index}", order_id=f"ORD-T{index}")

    async def export(path: str) -> Any:
        return await pay.client.get(path, headers=auth)

    for limit, truncated, rows in ((10_000, False, 3), (3, False, 3), (2, True, 2), (1, True, 1)):
        monkeypatch.setattr(pay_ops, "EXPORT_ROW_LIMIT", limit)
        document = (await export("/v1/pay/export.json")).json()
        assert (document["truncated"], document["limit"], len(document["orders"])) == (truncated, limit, rows), limit
        assert document["summary"]["order_count"] == 3  # the summary always covers the whole filtered set
        csv_response = await export("/v1/pay/export.csv")
        assert csv_response.headers["x-kasgate-export-truncated"] == ("true" if truncated else "false"), limit
        assert len(list(csv.DictReader(io.StringIO(csv_response.text)))) == rows
    empty_id, empty_auth = await _merchant(pay, sessionmaker, "ops-trunc-empty", OTHER_ADDRESS)
    assert empty_id != merchant_id
    empty = await pay.client.get("/v1/pay/export.csv", headers=empty_auth)
    assert empty.headers["x-kasgate-export-truncated"] == "false"
    assert (await pay.client.get("/v1/pay/export.json", headers=empty_auth)).json()["truncated"] is False


# ---------------------------------------------------------------- Round 2: unix epoch seconds in from_ts / to_ts


def test_parse_ts_accepts_epoch_seconds_iso_and_dates() -> None:
    assert _parse_ts("1765497600", "from_ts") == datetime(2025, 12, 12, 0, 0, tzinfo=UTC)
    assert _parse_ts("0", "from_ts") == datetime(1970, 1, 1, tzinfo=UTC)
    assert _parse_ts("2025-12-12", "from_ts") == datetime(2025, 12, 12, tzinfo=UTC)
    assert _parse_ts("2025-12-12T00:00:00Z", "from_ts") == datetime(2025, 12, 12, tzinfo=UTC)
    assert _parse_ts("2025-12-12T07:00:00+07:00", "from_ts") == datetime(2025, 12, 12, tzinfo=UTC).astimezone(UTC)
    assert _parse_ts(None, "from_ts") is None
    for bad in ("-1", "12abc", "1.5", "253402300800", "9" * 13, "\u0661\u0662\u0663", "", "yesterday"):
        with pytest.raises(pay_ops.PayApiError) as raised:
            _parse_ts(bad, "from_ts")
        assert raised.value.status_code == 422, bad


async def test_epoch_seconds_filters_orders_and_both_exports(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-epoch")
    settled = await _settled(pay, merchant_id, auth, "ops-epoch-pay")
    created = datetime.fromisoformat(settled["created_at"].replace("Z", "+00:00"))
    before, after = int((created - timedelta(hours=1)).timestamp()), int((created + timedelta(hours=1)).timestamp())

    def ids(path: str, query: str) -> Any:
        return pay.client.get(f"{path}?{query}", headers=auth)

    def csv_ids(text: str) -> list[str]:
        return [row["session_id"] for row in csv.DictReader(io.StringIO(text))]

    sid = settled["session_id"]
    for query, expected in (
        (f"from_ts={before}&to_ts={after}", [sid]),
        (f"from_ts={before}", [sid]),
        (f"to_ts={after}", [sid]),
        (f"from_ts={after}", []),
        (f"to_ts={before}", []),
        (f"from_ts={before}&to_ts={before + 1}", []),
        (f"from_ts={created.date().isoformat()}&to_ts={after}", [sid]),
        (f"from_ts={before}&to_ts={(created + timedelta(days=1)).date().isoformat()}", [sid]),
    ):
        listing = await ids("/v1/pay/orders", query)
        assert listing.status_code == 200, (query, listing.text)
        assert [o["session_id"] for o in listing.json()["orders"]] == expected, query
        as_json = await ids("/v1/pay/export.json", query)
        assert [o["session_id"] for o in as_json.json()["orders"]] == expected, query
        as_csv = await ids("/v1/pay/export.csv", query)
        assert csv_ids(as_csv.text) == expected, query
    for path in ("/v1/pay/orders", "/v1/pay/export.csv", "/v1/pay/export.json"):
        for bad in ("-5", "253402300800", "9999999999999", "12abc", "1e9"):
            for name in ("from_ts", "to_ts"):
                response = await ids(path, f"{name}={bad}")
                assert (response.status_code, response.json()["error"]) == (422, "invalid_request"), (path, name, bad)


# ---------------------------------------------------------------- Round 2: refund sandbox guard


async def test_refund_sandbox_simulate_is_testnet_only(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "ops-sandbox-guard")
    session = await _order_session(pay, merchant_id, auth, demo=True)
    sid = session["session_id"]
    await pay.confirm(sid, {"sandbox_simulate": True})
    refund = (await pay.client.post(f"/v1/pay/orders/{sid}/refunds", json={}, headers=auth)).json()
    url = f"/v1/pay/orders/{sid}/refunds/{refund['refund_id']}/confirm"
    pay.use_network("kaspa:mainnet")
    response = await pay.client.post(url, json={"sandbox_simulate": True}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (403, "pay_testnet_only")
    async with sessionmaker() as db:
        stored = (await db.execute(select(PayRefund).where(PayRefund.refund_id == refund["refund_id"]))).scalar_one()
        assert stored.status == "awaiting_payout" and stored.tx_hash is None
    pay.use_network("kaspa:testnet-10")
    done = await pay.client.post(url, json={"sandbox_simulate": True}, headers=auth)
    assert done.status_code == 200 and done.json()["settlement_mode"] == "tn10_sandbox"
