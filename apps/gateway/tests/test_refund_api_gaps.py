"""Refund API gaps: public receipt refund status, Mainnet stablecoin refund confirmation, merchant refund basis."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import PayOrder, PayRefund
from app.settlement_verifier import DestinationArrivalProof
from app.swap.destination import DestinationCheck, DestinationOutcome
from tests.conftest import OTHER_ADDRESS
from tests.test_pay_checkout import (  # noqa: F401
    EVM_ADDRESS,
    EVM_INPUT,
    PayHarness,
    pay,
)
from tests.test_pay_ops import _merchant, _order_session, _settled

EVM_TX = "0x" + "ab" * 32


# ---------------------------------------------------------------- receipt refund status


async def _add_refund(
    maker: async_sessionmaker[AsyncSession],
    session_id: str,
    *,
    asset: str,
    sompi: int,
    usd: str,
    status: str = "completed",
    tx: str | None = None,
) -> str:
    async with maker.begin() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
        refund_id = "rfd_" + uuid.uuid4().hex
        db.add(
            PayRefund(
                refund_id=refund_id,
                pay_order_id=order.id,
                merchant_id=order.merchant_id,
                session_id=session_id,
                status=status,
                asset=asset,
                chain="kaspa" if asset == "KAS" else "base",
                refund_sompi=sompi,
                refund_usd=Decimal(usd),
                recipient_address=OTHER_ADDRESS if asset == "KAS" else EVM_ADDRESS,
                payout_uri="x",
                memo="m",
                tx_hash=tx if status == "completed" else None,
                settlement_mode="l1" if status == "completed" else None,
                completed_at=datetime.now(UTC) if status == "completed" else None,
            )
        )
    return refund_id


async def _receipt(pay: PayHarness, sid: str) -> dict[str, Any]:
    response = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


async def test_receipt_refund_status_none_partial_and_full(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "gaps-receipt")
    settled = await _settled(pay, merchant_id, auth, "gaps-receipt-pay")
    sid = settled["session_id"]
    body = await _receipt(pay, sid)
    assert body["refund_status"] == "none"
    assert body["refunds"] == []

    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == sid))).scalar_one()
        gross = order.gross_sompi

    pending_tx = "11" * 32
    await _add_refund(sessionmaker, sid, asset="KAS", sompi=gross, usd="1.00", status="awaiting_payout", tx=pending_tx)
    body = await _receipt(pay, sid)
    assert body["refund_status"] == "none" and body["refunds"] == []

    first = "22" * 32
    first_id = await _add_refund(sessionmaker, sid, asset="KAS", sompi=gross // 4, usd="0.10", tx=first)
    body = await _receipt(pay, sid)
    assert body["refund_status"] == "partial"
    assert len(body["refunds"]) == 1
    item = body["refunds"][0]
    assert set(item) == {"refund_id", "status", "asset", "chain", "amount_base_units", "txid", "completed_at"}
    assert item["refund_id"] == first_id
    assert item["status"] == "completed"
    assert item["asset"] == "KAS" and item["chain"] == "kaspa"
    assert item["amount_base_units"] == str(gross // 4)
    assert item["txid"] == first
    assert item["completed_at"].endswith("Z")
    assert OTHER_ADDRESS not in str(body) and "recipient" not in str(body["refunds"])

    usdc_tx = "0x" + "44" * 32
    await _add_refund(sessionmaker, sid, asset="USDC", sompi=gross, usd="2.50", tx=usdc_tx)
    body = await _receipt(pay, sid)
    assert body["refund_status"] == "full"
    assert [r["txid"] for r in body["refunds"]] == [first, usdc_tx]
    assert [r["status"] for r in body["refunds"]] == ["completed", "completed"]
    usdc = body["refunds"][1]
    assert usdc["asset"] == "USDC" and usdc["chain"] == "base"
    assert usdc["amount_base_units"] == "2500000"
    assert EVM_ADDRESS not in str(body)


# ---------------------------------------------------------------- mainnet stablecoin confirmation


class _FakeDestination:
    def __init__(self, outcome: DestinationOutcome, reason: str | None, amount: int, rail: str = "base_usdc") -> None:
        self.outcome = outcome
        self.reason = reason
        self.amount = amount
        self.rail = rail
        self.calls: list[dict[str, Any]] = []

    async def check(self, **kwargs: Any) -> DestinationCheck:
        self.calls.append(kwargs)
        proof = DestinationArrivalProof(
            rail=self.rail,
            tx_hash=kwargs["tx_hash"],
            token_contract="0x0",
            recipient=kwargs["recipient"],
            amount_atomic=self.amount,
            block_number=1,
            confirmations=12,
            verified=self.outcome == DestinationOutcome.VERIFIED,
            failure_reason=self.reason,
        )
        return DestinationCheck(self.outcome, self.reason, proof)


async def _stable_refund(
    pay: PayHarness, maker: async_sessionmaker[AsyncSession], slug: str, asset: str = "USDC", chain: str = "base"
) -> tuple[dict[str, str], str, str]:
    merchant_id, auth = await _merchant(pay, maker, slug)
    session = await _order_session(
        pay,
        merchant_id,
        auth,
        demo=True,
        settlement_asset=asset,
        settlement_chain=chain,
        settlement_address=EVM_ADDRESS,
        customer_refund_address=EVM_INPUT,
    )
    sid = session["session_id"]
    assert (await pay.confirm(sid, {"sandbox_simulate": True})).status_code == 200
    created = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds", json={"asset": asset, "amount_usd": "2.00"}, headers=auth
    )
    assert created.status_code == 201, created.text
    return auth, sid, created.json()["refund_id"]


@pytest.mark.parametrize(("asset", "chain"), [("USDC", "base"), ("USDT", "base"), ("USDT", "bnb")])
async def test_mainnet_stablecoin_refund_confirms_when_payout_is_proven(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], asset: str, chain: str
) -> None:
    auth, sid, refund_id = await _stable_refund(pay, sessionmaker, f"gaps-ok-{asset}-{chain}", asset, chain)
    fake = _FakeDestination(DestinationOutcome.VERIFIED, None, 2 * 10**18 if chain == "bnb" else 2_000_000)
    pay.app.state.destination_verifier = fake
    pay.use_network("kaspa:mainnet")
    try:
        done = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds/{refund_id}/confirm", json={"tx_hash": EVM_TX}, headers=auth
        )
    finally:
        pay.use_network("kaspa:testnet-10")
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    assert done.json()["settlement_mode"] == "l1"
    assert done.json()["tx_hash"] == EVM_TX
    assert fake.calls and fake.calls[0]["recipient"]


@pytest.mark.parametrize(
    ("reason", "amount", "error"),
    [
        ("underpaid", 1, "refund_underpaid"),
        ("wrong_recipient", 2_000_000, "refund_payout_not_found"),
        ("wrong_token_contract", 2_000_000, "refund_token_mismatch"),
    ],
)
async def test_mainnet_stablecoin_refund_rejects_bad_payouts(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    reason: str,
    amount: int,
    error: str,
) -> None:
    auth, sid, refund_id = await _stable_refund(pay, sessionmaker, f"gaps-bad-{reason}")
    pay.app.state.destination_verifier = _FakeDestination(DestinationOutcome.REJECTED, reason, amount)
    pay.use_network("kaspa:mainnet")
    try:
        response = await pay.client.post(
            f"/v1/pay/orders/{sid}/refunds/{refund_id}/confirm", json={"tx_hash": EVM_TX}, headers=auth
        )
    finally:
        pay.use_network("kaspa:testnet-10")
    assert response.status_code == 402, response.text
    assert response.json()["error"] == error
    async with sessionmaker() as db:
        stored = (await db.execute(select(PayRefund).where(PayRefund.refund_id == refund_id))).scalar_one()
        assert stored.status == "awaiting_payout" and stored.tx_hash is None


async def test_testnet_stablecoin_refund_still_requires_sandbox(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth, sid, refund_id = await _stable_refund(pay, sessionmaker, "gaps-tn10")
    response = await pay.client.post(
        f"/v1/pay/orders/{sid}/refunds/{refund_id}/confirm", json={"tx_hash": EVM_TX}, headers=auth
    )
    assert (response.status_code, response.json()["error"]) == (422, "stablecoin_refund_unverifiable")


# ---------------------------------------------------------------- merchant refund basis


async def test_refund_basis_defaults_and_amount_computation(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "gaps-basis")
    me = await pay.client.get("/v1/merchants/me", headers=auth)
    assert me.status_code == 200 and me.json()["refund_basis_default"] == "kas_amount"

    # Default kas_amount: an omitted amount refunds the original KAS amount.
    settled = await _settled(pay, merchant_id, auth, "gaps-basis-kas")
    kas_refund = await pay.client.post(f"/v1/pay/orders/{settled['session_id']}/refunds", json={}, headers=auth)
    assert kas_refund.status_code == 201, kas_refund.text
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == settled["session_id"]))).scalar_one()
    assert kas_refund.json()["refund_sompi"] == order.gross_sompi

    patched = await pay.client.patch("/v1/merchants/me", json={"refund_basis_default": "usd_value"}, headers=auth)
    assert patched.status_code == 200, patched.text
    assert patched.json()["refund_basis_default"] == "usd_value"
    assert (await pay.client.get("/v1/merchants/me", headers=auth)).json()["refund_basis_default"] == "usd_value"
    for bad_value in ("usd", "kas", "eur", None):
        bad = await pay.client.patch("/v1/merchants/me", json={"refund_basis_default": bad_value}, headers=auth)
        assert bad.status_code == 422, bad.text

    # usd_value: an omitted amount refunds the original USD value, converted to KAS at the locked rate.
    other = await _settled(pay, merchant_id, auth, "gaps-basis-usd")
    usd_refund = await pay.client.post(f"/v1/pay/orders/{other['session_id']}/refunds", json={}, headers=auth)
    assert usd_refund.status_code == 201, usd_refund.text
    async with sessionmaker() as db:
        order2 = (await db.execute(select(PayOrder).where(PayOrder.session_id == other["session_id"]))).scalar_one()
    from app.pay_orders import sompi_of_usd

    expected = min(sompi_of_usd(Decimal(order2.amount_usd), Decimal(order2.kas_usd_rate)), order2.gross_sompi)
    assert usd_refund.json()["refund_usd"] == f"{Decimal(order2.amount_usd):.2f}"
    assert usd_refund.json()["refund_sompi"] == expected

    explicit = await pay.client.post(
        f"/v1/pay/orders/{other['session_id']}/refunds", json={"amount_usd": "0.01"}, headers=auth
    )
    assert explicit.status_code in (201, 422)


def test_no_custody_in_refund_confirmation_source() -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "app" / "pay_ops.py").read_text()
    start = source.index("async def _verify_stablecoin_refund_payout")
    end = source.index("async def _tx_hash_used")
    chunk = source[start:end]
    for banned in ("send_transaction", "sign_", "private_key", "transfer("):
        assert banned not in chunk
