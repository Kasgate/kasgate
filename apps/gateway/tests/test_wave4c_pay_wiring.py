# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)
"""Wave 4C PR-4C-1: KasGate Pay checkout wired to the non-custodial stablecoin swap flow.

Checkout lock (2-output instructions) -> buyer txid bind (Redis txid lock before verification) -> SwapPoller.poll_once
-> destination-chain payout verification -> finished + Receipt v2 + pay.stablecoin_settled + ops export; plus the
fail-closed destination cases, the poller's per-row isolation, the lifespan wiring and the checkout guards.
"""

import asyncio
import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.main as app_main
from app.chain_guard import scoped_redis_key
from app.config import get_settings
from app.models import PayOrder, StablecoinSettlement, WebhookEvent
from app.pay_routes import (
    DESTINATION_UNCONFIRMED,
    DESTINATION_VERIFICATION_FAILED,
    DUPLICATE_PAYOUT_TX_HASH,
    PROVIDER_STATUS_MISMATCH,
)
from app.pay_routes import router as stablecoin_router
from app.payments import PaymentVerificationError
from app.receipts import current_key_id, verify_receipt
from app.settlement_verifier import DestinationArrivalProof
from app.swap.binding import MalformedPayoutHashError, canonical_payout_hash
from app.swap.destination import (
    RAIL_TOKEN_CONTRACTS,
    RAIL_VERIFIER_LABELS,
    DestinationOutcome,
    RailDestinationVerifier,
    Tn10MockDestinationVerifier,
    build_destination_verifier,
)
from app.swap.mock_provider import MockSwapProvider, mock_deposit_address
from app.swap.oracle import GatewayRateOracleFeed
from app.swap.poller import SwapPoller, poller_config
from app.swap.router import StablecoinSettlementRouter
from app.swap.types import StablecoinRail, SwapOrderResult, SwapOrderStatus, SwapProviderUnavailableError
from app.swap.verifier import NodeBuyerTxVerifier
from tests.conftest import MERCHANT_ADDRESS, TREASURY, SettingsOverride, StubEngine
from tests.test_pay_checkout import (  # noqa: F401  (pytest fixture)
    PayHarness,
    pay,
    session_body,
)
from tests.test_pay_ops import PAY_EVENTS
from tests.test_pay_ops import _merchant as _ops_merchant
from tests.test_wave4b_swap_router import REFUND, TRON_PAYOUT, USDC_PAYOUT, FakeVerifier, _mock_router, _rate

RAILS = [
    pytest.param("USDC", "base", USDC_PAYOUT, StablecoinRail.BASE_USDC, id="base:usdc"),
    pytest.param("USDT", "trc20", TRON_PAYOUT, StablecoinRail.TRON_USDT, id="tron:usdt"),
]
OTHER_EVM = "0x" + "b2" * 20
OTHER_TOKEN = "0x" + "c3" * 20


async def _merchant(pay: PayHarness, maker: async_sessionmaker[AsyncSession]) -> tuple[str, dict[str, str]]:
    return await _ops_merchant(pay, maker, f"w4c-{uuid.uuid4().hex[:10]}")


async def _checkout(
    pay: PayHarness,
    merchant_id: str,
    auth: dict[str, str],
    asset: str = "USDC",
    chain: str = "base",
    payout: str = USDC_PAYOUT,
    **overrides: Any,
) -> httpx.Response:
    fields: dict[str, Any] = {
        "merchant_id": merchant_id,
        "settlement_asset": asset,
        "settlement_chain": chain,
        "settlement_address": payout,
        "buyer_refund_address": REFUND,
    }
    fields.update(overrides)
    return await pay.client.post("/v1/pay/sessions", json=session_body(**fields), headers=auth)


async def _locked(
    pay: PayHarness, merchant_id: str, auth: dict[str, str], asset: str = "USDC", chain: str = "base", **kw: Any
) -> dict[str, Any]:
    payout = USDC_PAYOUT if chain == "base" else TRON_PAYOUT
    created = await _checkout(pay, merchant_id, auth, asset, chain, payout, **kw)
    assert created.status_code == 201, created.text
    session: dict[str, Any] = created.json()
    return session


async def _bind(pay: PayHarness, session: dict[str, Any], txid: str) -> dict[str, Any]:
    confirmed = await pay.confirm(session["session_id"], {"txid": txid})
    assert confirmed.status_code == 200, confirmed.text
    body: dict[str, Any] = confirmed.json()
    return body


async def _row(maker: async_sessionmaker[AsyncSession], settlement_id: str) -> StablecoinSettlement:
    async with maker() as db:
        row = await db.get(StablecoinSettlement, uuid.UUID(settlement_id))
    assert row is not None
    return row


async def _order(maker: async_sessionmaker[AsyncSession], session_id: str) -> PayOrder:
    async with maker() as db:
        return (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()


async def _events(maker: async_sessionmaker[AsyncSession], merchant_id: str) -> list[str]:
    async with maker() as db:
        rows = await db.execute(
            select(WebhookEvent.event_type)
            .where(WebhookEvent.merchant_id == uuid.UUID(merchant_id))
            .order_by(WebhookEvent.created_at, WebhookEvent.id)
        )
    return [row[0] for row in rows]


async def _export(pay: PayHarness, auth: dict[str, str], session_id: str) -> tuple[dict[str, Any], dict[str, str]]:
    exported = await pay.client.get("/v1/pay/export.json", headers=auth)
    assert exported.status_code == 200, exported.text
    order = next(o for o in exported.json()["orders"] if o["session_id"] == session_id)
    as_csv = await pay.client.get("/v1/pay/export.csv", headers=auth)
    assert as_csv.status_code == 200, as_csv.text
    rows = list(csv.DictReader(io.StringIO(as_csv.text)))
    line = next(r for r in rows if r["session_id"] == session_id)
    return order, line


class ScriptedArrival:
    """A DestinationVerifier double: proves the payout it is asked about, tampered as scripted (the last mode
    repeats). Modes: ok, pending, rpc_down, wrong_recipient, underpaid, reverted, wrong_token."""

    def __init__(self, label: str, token: str, *modes: str) -> None:
        self._rail = label
        self.token = token
        self.modes = list(modes or ("ok",))
        self.calls: list[dict[str, Any]] = []

    @property
    def rail(self) -> str:
        return self._rail

    async def verify_arrival(
        self, *, tx_hash: str, merchant_destination_address: str, expected_amount_atomic: int, min_confirmations: int
    ) -> DestinationArrivalProof:
        self.calls.append(
            {"tx_hash": tx_hash, "recipient": merchant_destination_address, "amount": expected_amount_atomic}
        )
        mode = self.modes.pop(0) if len(self.modes) > 1 else self.modes[0]
        fields: dict[str, Any] = {
            "rail": self._rail,
            "tx_hash": tx_hash,
            "token_contract": self.token,
            "recipient": merchant_destination_address,
            "amount_atomic": expected_amount_atomic,
            "block_number": 1_000,
            "confirmations": min_confirmations,
            "verified": True,
            "failure_reason": None,
        }
        if mode == "pending":
            fields.update(verified=False, failure_reason="insufficient_confirmations", confirmations=1)
        elif mode == "rpc_down":
            fields.update(verified=False, failure_reason="rpc_unavailable")
        elif mode == "wrong_recipient":
            fields.update(recipient=OTHER_EVM)
        elif mode == "underpaid":
            fields.update(amount_atomic=expected_amount_atomic - 1)
        elif mode == "reverted":
            fields.update(verified=False, failure_reason="tx_failed")
        elif mode == "wrong_token":
            fields.update(token_contract=OTHER_TOKEN)
        else:
            assert mode == "ok", mode
        return DestinationArrivalProof(**fields)


def _scripted(app: FastAPI, rail: StablecoinRail, *modes: str) -> ScriptedArrival:
    arrival = ScriptedArrival(RAIL_VERIFIER_LABELS[rail], RAIL_TOKEN_CONTRACTS[rail], *modes)
    app.state.destination_verifier = RailDestinationVerifier(
        {rail: arrival}, token_contracts=RAIL_TOKEN_CONTRACTS, rail_labels=RAIL_VERIFIER_LABELS
    )
    return arrival


def _poller(app: FastAPI, maker: async_sessionmaker[AsyncSession]) -> SwapPoller:
    return SwapPoller(app.state, maker, interval_seconds=3600, batch_size=50)


def _txid(label: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, label).hex * 2


# ---------------------------------------------------------------- E2E: checkout -> bind -> poll -> verify -> settle


@pytest.mark.parametrize(("asset", "chain", "payout", "rail"), RAILS)
async def test_end_to_end_checkout_bind_poll_destination_verify_and_settle(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
    asset: str,
    chain: str,
    payout: str,
    rail: StablecoinRail,
    legacy_tron_rail: None,
) -> None:
    override_settings(swap_protocol_fee_bps="75")
    _mock_router(app, steps_to_finish=4)
    buyer = FakeVerifier(redis)
    app.state.swap_buyer_verifier = buyer
    destination = Tn10MockDestinationVerifier()
    app.state.destination_verifier = destination
    merchant_id, auth = await _merchant(pay, sessionmaker)

    # 1. Checkout lock: the buyer's ONE atomic 2-output transaction; KasGate is never the deposit.
    session = await _locked(pay, merchant_id, auth, asset, chain, amount_usd="40.00")
    block = session["stablecoin_settlement"]
    x, fee = block["swap_input_sompi"], block["protocol_fee_sompi"]
    assert (block["rail"], block["provider"], block["status"], block["fee_bearer"]) == (
        rail.value,
        "mock",
        "waiting",
        "buyer",
    )
    assert block["deposit_address"] == mock_deposit_address() == session["deposit_address"] != TREASURY
    assert block["treasury_address"] == TREASURY
    assert fee == (x * 75 + 9_999) // 10_000 >= 20_000_000  # exact 0.75 % from 26.67 KAS
    assert block["total_buyer_sompi"] == x + fee == session["quoted_sompi"]
    assert block["outputs"] == [
        {"role": "swap_deposit", "address": mock_deposit_address(), "amount_sompi": x},
        {"role": "protocol_fee", "address": TREASURY, "amount_sompi": fee},
    ]
    assert block["buyer_refund_address"] == REFUND and block["merchant_payout_address"].lower() == payout.lower()
    assert block["merchant_payout_usd"] == "40.000000" and block["quote_expires_at"]
    assert set(block["beta_caps"]) >= {"max_checkout_usd"}
    settlement_id = block["settlement_id"]
    order = await _order(sessionmaker, session["session_id"])
    assert (order.deposit_address, order.gross_sompi, order.platform_fee_sompi) == (
        mock_deposit_address(),
        x + fee,
        fee,
    )
    assert order.net_settlement_sompi == x and order.status == "pending"

    # 2. Bind the buyer txid: locked in Redis BEFORE the 2-output verification.
    txid = _txid(f"e2e-{rail.value}")
    bound = await _bind(pay, session, txid.upper())
    assert buyer.locked_during == [True] and buyer.calls[0]["tx_id"] == txid
    assert buyer.calls[0]["swap_input_sompi"] == x and buyer.calls[0]["protocol_fee_sompi"] == fee
    assert bound["stablecoin_settlement"]["buyer_kas_txid"] == txid
    assert bound["stablecoin_settlement"]["status"] == "confirming"
    assert bound["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] is None
    assert await redis.exists(scoped_redis_key("kaspa:testnet-10", "swap", "txid", txid))
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed"]
    assert (bound["status"], bound["reconciliation_status"]) == ("processing", "kas_confirmed")
    # A repeated public confirm of the bound session answers with the stored state: no second verification, no poll.
    again = await pay.confirm(session["session_id"], {"txid": _txid("other")})
    assert again.status_code == 200 and again.json()["status"] == "processing"
    assert again.json()["stablecoin_settlement"]["buyer_kas_txid"] == txid
    assert len(buyer.calls) == 1
    sandbox = await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    assert (sandbox.status_code, sandbox.json()["error"]) == (422, "stablecoin_txid_required")

    # 3. The background poller walks the provider lifecycle; destination verification gates FINISHED.
    poller = _poller(app, sessionmaker)
    first = await poller.poll_once()
    assert (first.polled, first.in_flight, first.finished, first.errors) == (1, 1, 0, 0)
    assert (await _row(sessionmaker, settlement_id)).status == "exchanging"
    second = await poller.poll_once()
    assert (second.polled, second.in_flight) == (1, 1)
    assert (await _row(sessionmaker, settlement_id)).status == "sending"
    third = await poller.poll_once()
    assert (third.polled, third.finished, third.errors) == (1, 1, 0)
    fourth = await poller.poll_once()
    assert fourth.polled == 0  # finished settlements leave the in-flight set

    row = await _row(sessionmaker, settlement_id)
    expected_hash = MockSwapProvider.stablecoin_tx_hash(rail, row.swap_order_id)
    assert row.status == "finished" and row.merchant_stablecoin_tx_hash == expected_hash
    assert (row.buyer_kas_txid, row.swap_tx_hash) == (txid, txid)
    assert row.error_code is None and row.settled_at is not None

    # Receipt v2 binds the 3 hashes and verifies.
    receipt = row.receipt_proof
    assert receipt is not None
    key = current_key_id(get_settings())
    assert key is not None
    verify_receipt(receipt, pubkeys=key, network="kaspa:testnet-10")
    proof = receipt["stablecoin_settlement"]
    assert (proof["buyer_kas_txid"], proof["swap_tx_hash"], proof["merchant_stablecoin_tx_hash"]) == (
        txid,
        txid,
        expected_hash,
    )

    order = await _order(sessionmaker, session["session_id"])
    assert (order.status, order.reconciliation_status, order.kas_tx_id) == ("settled", "stablecoin_settled", txid)
    assert order.settlement_tx_hash == expected_hash
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed", "pay.stablecoin_settled"]

    # The buyer's session reads the settled state (DB overlay).
    read = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert read["stablecoin_settlement"]["status"] == "finished"
    assert read["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] == expected_hash

    # Ops exports carry the rail, provider and the 3 hashes (JSON + CSV).
    exported, line = await _export(pay, auth, session["session_id"])
    assert (exported["stablecoin_rail"], exported["provider"]) == (rail.value, "mock")
    assert (exported["buyer_kas_txid"], exported["swap_tx_hash"]) == (txid, txid)
    assert exported["merchant_stablecoin_tx_hash"] == expected_hash
    assert exported["stablecoin_settlement"]["status"] == "finished"
    assert (line["rail"], line["provider"], line["buyer_kas_txid"]) == (rail.value, "mock", txid)
    assert (line["swap_tx_hash"], line["merchant_stablecoin_tx_hash"]) == (txid, expected_hash)


# ---------------------------------------------------------------- destination verification fails closed


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("wrong_recipient", "wrong_recipient"),
        ("underpaid", "underpaid"),
        ("reverted", "tx_failed"),
        ("wrong_token", "wrong_token_contract"),
    ],
)
@pytest.mark.parametrize(("asset", "chain", "payout", "rail"), RAILS)
async def test_destination_mismatch_fails_closed_without_receipt_or_webhook(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    asset: str,
    chain: str,
    payout: str,
    rail: StablecoinRail,
    mode: str,
    reason: str,
    legacy_tron_rail: None,
) -> None:
    _mock_router(app, steps_to_finish=2)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    arrival = _scripted(app, rail, mode)
    merchant_id, auth = await _merchant(pay, sessionmaker)
    session = await _locked(pay, merchant_id, auth, asset, chain)
    settlement_id = session["stablecoin_settlement"]["settlement_id"]
    txid = _txid(f"bad-{rail.value}-{mode}")
    await _bind(pay, session, txid)

    report = await _poller(app, sessionmaker).poll_once()
    assert (report.polled, report.failed, report.finished, report.errors) == (1, 1, 0, 0)
    assert len(arrival.calls) == 1 and arrival.calls[0]["recipient"].lower() == payout.lower()
    row = await _row(sessionmaker, settlement_id)
    assert (row.status, row.error_code) == ("failed", DESTINATION_VERIFICATION_FAILED)
    assert row.error_message is not None and reason in row.error_message
    assert row.merchant_stablecoin_tx_hash is None and row.settled_at is None and row.receipt_proof is None
    order = await _order(sessionmaker, session["session_id"])
    assert order.reconciliation_status != "stablecoin_settled" and order.settlement_tx_hash is None
    assert "pay.stablecoin_settled" not in await _events(sessionmaker, merchant_id)
    # The buyer txid stays locked (it was verified on-chain); a failed settlement is never polled again.
    assert await redis.exists(scoped_redis_key("kaspa:testnet-10", "swap", "txid", txid))
    assert (await _poller(app, sessionmaker).poll_once()).polled == 0
    exported, line = await _export(pay, auth, session["session_id"])
    assert exported["merchant_stablecoin_tx_hash"] is None and line["merchant_stablecoin_tx_hash"] == ""
    assert exported["stablecoin_settlement"]["error_code"] == DESTINATION_VERIFICATION_FAILED


@pytest.mark.parametrize("transient", ["pending", "rpc_down"])
async def test_transient_destination_result_stays_sending_then_settles_on_the_next_poll(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    transient: str,
) -> None:
    _mock_router(app, steps_to_finish=2)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    arrival = _scripted(app, StablecoinRail.BASE_USDC, transient, "ok")
    merchant_id, auth = await _merchant(pay, sessionmaker)
    session = await _locked(pay, merchant_id, auth)
    settlement_id = session["stablecoin_settlement"]["settlement_id"]
    await _bind(pay, session, _txid(f"transient-{transient}"))
    poller = _poller(app, sessionmaker)

    first = await poller.poll_once()
    assert (first.polled, first.in_flight, first.finished, first.failed) == (1, 1, 0, 0)
    row = await _row(sessionmaker, settlement_id)
    assert (row.status, row.error_code) == ("sending", DESTINATION_UNCONFIRMED)
    assert row.merchant_stablecoin_tx_hash is not None  # kept: the same payout is re-checked next tick
    assert row.receipt_proof is None and row.settled_at is None
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed"]

    second = await poller.poll_once()
    assert (second.polled, second.finished) == (1, 1)
    row = await _row(sessionmaker, settlement_id)
    assert (row.status, row.error_code) == ("finished", None) and row.receipt_proof is not None
    assert len(arrival.calls) == 2 and arrival.calls[0]["tx_hash"] == arrival.calls[1]["tx_hash"]
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed", "pay.stablecoin_settled"]


async def test_unconfigured_live_rail_never_finishes(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    legacy_tron_rail: None,
) -> None:
    _mock_router(app, steps_to_finish=2)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    _scripted(app, StablecoinRail.BASE_USDC, "ok")  # only base:usdc is configured
    merchant_id, auth = await _merchant(pay, sessionmaker)
    session = await _locked(pay, merchant_id, auth, "USDT", "trc20")
    await _bind(pay, session, _txid("unconfigured"))
    report = await _poller(app, sessionmaker).poll_once()
    assert (report.in_flight, report.finished) == (1, 0)
    row = await _row(sessionmaker, session["stablecoin_settlement"]["settlement_id"])
    assert (row.status, row.error_code, row.receipt_proof) == ("sending", DESTINATION_UNCONFIRMED, None)


# ---------------------------------------------------------------- destination verifier units


async def test_live_destination_verifier_fails_closed_when_a_rail_is_unconfigured() -> None:
    live = get_settings().model_copy(update={"swap_provider_mode": "live"})
    none = build_destination_verifier(live, environ={})
    try:
        assert not none.is_mock and none.configured_rails == frozenset()
        check = await none.check(
            rail=StablecoinRail.BASE_USDC,
            provider="changenow",
            tx_hash="0x" + "ab" * 32,
            recipient=USDC_PAYOUT,
            amount_usd=Decimal("10"),
        )
        assert (check.outcome, check.reason) == (DestinationOutcome.PENDING, "destination_verifier_unconfigured")
    finally:
        await none.aclose()
    base_only = build_destination_verifier(live, environ={"SWAP_DEST_BASE_RPC_URL": "https://base.example/rpc"})
    try:
        assert base_only.configured_rails == frozenset({StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT})
    finally:
        await base_only.aclose()
    both = build_destination_verifier(
        live,
        environ={
            "SWAP_DEST_BASE_RPC_URL": "https://base.example/rpc",
            "SWAP_DEST_BNB_RPC_URL": "https://bnb.example/rpc",
            "SWAP_DEST_SOLANA_RPC_URL": "https://solana.example/rpc",
            "SWAP_DEST_TRON_API_URL": "https://tron.example",
            "SWAP_DEST_TRON_API_KEY": "tron-secret-key",
        },
    )
    try:
        assert both.configured_rails == frozenset(StablecoinRail)
    finally:
        await both.aclose()
    assert isinstance(build_destination_verifier(get_settings()), Tn10MockDestinationVerifier)


async def test_mock_destination_verifier_records_only_mock_provider_payouts() -> None:
    verifier = Tn10MockDestinationVerifier()
    tx = "0x" + "d4" * 32

    def reported(provider: str) -> SwapOrderResult:
        return SwapOrderResult.model_validate(
            {
                "provider": provider,
                "swap_order_id": "o-1",
                "rail": StablecoinRail.BASE_USDC,
                "deposit_address": mock_deposit_address(),
                "deposit_amount_sompi": 1_000,
                "expected_payout_amount": Decimal("10"),
                "payout_address": USDC_PAYOUT,
                "refund_address": REFUND,
                "rate_id": "r",
                "valid_until": datetime.now(UTC) + timedelta(minutes=10),
                "status": SwapOrderStatus.FINISHED,
                "raw_status": "finished",
                "merchant_stablecoin_tx_hash": tx,
            }
        )

    common: dict[str, Any] = {
        "rail": StablecoinRail.BASE_USDC,
        "tx_hash": tx,
        "recipient": USDC_PAYOUT,
        "amount_usd": Decimal("10"),
    }
    outsider = await verifier.check(provider="changenow", reported=reported("changenow"), **common)
    assert outsider.outcome is DestinationOutcome.PENDING  # a non-mock payout is never self-recorded
    ok = await verifier.check(provider="mock", reported=reported("mock"), **common)
    assert ok.verified
    wrong = await verifier.check(provider="mock", **{**common, "recipient": OTHER_EVM})
    assert wrong.outcome is DestinationOutcome.REJECTED
    more = await verifier.check(provider="mock", **{**common, "amount_usd": Decimal("10.01")})
    assert more.outcome is DestinationOutcome.REJECTED


# ---------------------------------------------------------------- SwapPoller


async def test_poller_isolates_a_failing_settlement(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    legacy_tron_rail: None,
) -> None:
    mock = _mock_router(app, steps_to_finish=2)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    app.state.destination_verifier = Tn10MockDestinationVerifier()
    merchant_id, auth = await _merchant(pay, sessionmaker)
    broken = await _locked(pay, merchant_id, auth, order_id="ORD-broken")
    healthy = await _locked(pay, merchant_id, auth, "USDT", "trc20", order_id="ORD-healthy")
    await _bind(pay, broken, _txid("broken"))
    await _bind(pay, healthy, _txid("healthy"))
    broken_id = broken["stablecoin_settlement"]["settlement_id"]
    broken_order = broken["stablecoin_settlement"]["swap_order_id"]
    original = mock.get_order_status

    async def flaky(*, swap_order_id: str) -> SwapOrderResult:
        if swap_order_id == broken_order:
            raise SwapProviderUnavailableError("provider timeout")
        return await original(swap_order_id=swap_order_id)

    mock.get_order_status = flaky  # type: ignore[method-assign]
    report = await _poller(app, sessionmaker).poll_once()
    assert (report.polled, report.finished, report.errors) == (2, 1, 1)
    assert report.errored_ids == [uuid.UUID(broken_id)]
    assert (await _row(sessionmaker, broken_id)).status == "confirming"
    assert (await _row(sessionmaker, healthy["stablecoin_settlement"]["settlement_id"])).status == "finished"

    mock.get_order_status = original  # type: ignore[method-assign]
    recovered = await _poller(app, sessionmaker).poll_once()
    assert (recovered.polled, recovered.finished, recovered.errors) == (1, 1, 0)


async def test_poller_selects_only_in_flight_rows_with_a_txid_oldest_first(
    pay: PayHarness, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    _mock_router(app, steps_to_finish=3)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    app.state.destination_verifier = Tn10MockDestinationVerifier()
    merchant_id, auth = await _merchant(pay, sessionmaker)
    unpaid = await _locked(pay, merchant_id, auth, order_id="ORD-unpaid")
    paid = [await _locked(pay, merchant_id, auth, order_id=f"ORD-{n}") for n in range(3)]
    for n, session in enumerate(paid):
        await _bind(pay, session, _txid(f"batch-{n}"))
    poller = SwapPoller(app.state, sessionmaker, interval_seconds=3600, batch_size=1, max_batches=2)
    seen: list[uuid.UUID] = [ids for ids, _merchant_id in await poller._in_flight(10)]
    expected = [uuid.UUID(s["stablecoin_settlement"]["settlement_id"]) for s in paid]
    assert seen == expected  # ordered by updated_at ASC; the unpaid one is never selected
    report = await poller.poll_once()
    assert report.polled == 2  # bounded per tick: batch_size * max_batches
    assert (await _row(sessionmaker, unpaid["stablecoin_settlement"]["settlement_id"])).status == "waiting"


async def test_poller_config_reads_the_environment(override_settings: SettingsOverride) -> None:
    settings = get_settings()
    default = poller_config(settings, {})
    assert (default.enabled, default.interval_seconds, default.batch_size) == (settings.swap_active, 15.0, 50)
    tuned = poller_config(settings, {"SWAP_POLLER_INTERVAL_SECONDS": "30", "SWAP_POLLER_ENABLED": "false"})
    assert (tuned.enabled, tuned.interval_seconds) == (False, 30.0)
    with pytest.raises(ValueError):
        poller_config(settings, {"SWAP_POLLER_INTERVAL_SECONDS": "soon"})
    with pytest.raises(ValueError):
        poller_config(settings, {"SWAP_POLLER_INTERVAL_SECONDS": "0"})
    override_settings(swap_enabled="false")
    assert not poller_config(get_settings(), {"SWAP_POLLER_ENABLED": "true"}).enabled


# ---------------------------------------------------------------- lifespan wiring


class _Closable:
    def __init__(self) -> None:
        self.closed = False

    async def dispose(self) -> None:
        self.closed = True


class _LifespanEngine(StubEngine):
    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


@pytest.mark.parametrize("enabled", [True, False])
async def test_lifespan_initializes_swap_state_and_runs_the_poller(
    monkeypatch: pytest.MonkeyPatch,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
    enabled: bool,
) -> None:
    override_settings(
        webhook_dispatcher_enabled="false",
        ledger_worker_enabled="false",
        prepaid_debit_sweeper_enabled="false",
        reputation_job_enabled="false",
        node_health_job_enabled="false",
        channels_enabled="false",
    )
    monkeypatch.setenv("SWAP_POLLER_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("SWAP_POLLER_INTERVAL_SECONDS", "3600")

    async def schema_ok(_engine: Any) -> None:
        return None

    async def guard_ok(_maker: Any, _redis: Any, _settings: Any) -> None:
        return None

    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    db = _Closable()
    monkeypatch.setattr(app_main, "check_database_schema", schema_ok)
    monkeypatch.setattr(app_main, "verify_chain_markers", guard_ok)
    monkeypatch.setattr(app_main, "get_sessionmaker", lambda: sessionmaker)
    monkeypatch.setattr(app_main.Redis, "from_url", lambda *args, **kwargs: fake_redis)
    monkeypatch.setattr(app_main, "kaspa_engine", _LifespanEngine())
    monkeypatch.setattr(app_main, "db_engine", db)

    application = app_main.create_app()
    async with application.router.lifespan_context(application):
        state = application.state
        assert isinstance(state.swap_router, StablecoinSettlementRouter)
        assert isinstance(state.swap_buyer_verifier, NodeBuyerTxVerifier)
        assert isinstance(state.destination_verifier, Tn10MockDestinationVerifier)
        poller = state.swap_poller
        assert isinstance(poller, SwapPoller) and poller.interval_seconds == 3600
        assert poller.running is enabled
        if enabled:
            for _ in range(200):
                if poller.ticks:
                    break
                await asyncio.sleep(0.01)
            assert poller.ticks == 1
    assert not poller.running and db.closed

    # Mounted exactly once (app.receipts includes app.pay_routes; main.py must not add it again).
    _assert_mounted_once(application)


def _assert_mounted_once(application: FastAPI) -> None:
    paths = [
        (getattr(route, "path", ""), tuple(sorted(getattr(route, "methods", None) or ())))
        for route in app_main.iter_leaf_routes(application.routes)
        if app_main.STABLECOIN_ROUTE_MARKER in getattr(route, "path", "")
    ]
    assert len(stablecoin_router.routes) == 6
    assert len(paths) == len(set(paths)) == len(stablecoin_router.routes)
    assert app_main.stablecoin_route_count(application) == len(stablecoin_router.routes)
    assert application.url_path_for("stablecoin_config") == "/v1/pay/stablecoin/config"


async def test_routes_are_mounted_once_and_the_fallback_builds_state_without_the_lifespan(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _assert_mounted_once(app)
    for name in ("swap_router", "swap_buyer_verifier", "destination_verifier"):
        assert getattr(app.state, name, None) is None
    config = await client.get("/v1/pay/stablecoin/config")
    assert config.status_code == 200 and config.json()["provider_mode"] == "mock"
    from app.pay_routes import resolve_buyer_verifier, resolve_destination_verifier, resolve_swap_router

    assert isinstance(resolve_swap_router(app.state), StablecoinSettlementRouter)
    assert resolve_swap_router(app.state) is app.state.swap_router
    assert isinstance(resolve_destination_verifier(app.state), Tn10MockDestinationVerifier)
    assert isinstance(resolve_buyer_verifier(app.state), NodeBuyerTxVerifier)  # over app.state.engine (not cached)


# ---------------------------------------------------------------- checkout guards


async def test_stablecoin_checkout_requires_a_buyer_owned_refund_address(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker)
    missing = await _checkout(pay, merchant_id, auth, buyer_refund_address=None)
    assert (missing.status_code, missing.json()["error"]) == (422, "buyer_refund_address_required")
    treasury = await _checkout(pay, merchant_id, auth, buyer_refund_address=TREASURY)
    assert (treasury.status_code, treasury.json()["error"]) == (422, "invalid_refund_address")
    deposit = await _checkout(pay, merchant_id, auth, buyer_refund_address=mock_deposit_address())
    assert deposit.status_code == 422
    async with sessionmaker() as db:
        assert (await db.execute(select(StablecoinSettlement))).first() is None
        assert (await db.execute(select(PayOrder))).first() is None  # nothing persisted for a refused checkout


async def test_stablecoin_checkout_enforces_the_beta_single_checkout_cap(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker)
    over = await _checkout(pay, merchant_id, auth, amount_usd="250.01")
    assert (over.status_code, over.json()["error"]) == (422, "swap_cap_exceeded")
    at_cap = await _checkout(pay, merchant_id, auth, amount_usd="250.00")
    assert at_cap.status_code == 201, at_cap.text
    async with sessionmaker() as db:
        assert len((await db.execute(select(StablecoinSettlement))).all()) == 1


async def test_stablecoin_checkout_needs_the_merchant_key_and_a_swap_rail(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker)
    anonymous = await _checkout(pay, merchant_id, {})
    assert (anonymous.status_code, anonymous.json()["error"]) == (401, "merchant_auth_required")
    custodial = await _checkout(
        pay,
        merchant_id,
        auth,
        settlement_asset="USDT",
        settlement_chain="base",
        settlement_address=USDC_PAYOUT,
        buyer_refund_address=None,
    )
    # usdt:base is a live swap rail: a checkout without the buyer's refund address is refused like usdc:base.
    assert (custodial.status_code, custodial.json()["error"]) == (422, "buyer_refund_address_required")
    with_refund = await _checkout(
        pay, merchant_id, auth, settlement_asset="USDT", settlement_chain="base", settlement_address=USDC_PAYOUT
    )
    assert with_refund.status_code == 201, with_refund.text
    assert with_refund.json()["stablecoin_settlement"]["rail"] == "base:usdt"


async def test_direct_kas_checkout_is_unchanged(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker)
    refused = await pay.client.post(
        "/v1/pay/sessions", json=session_body(merchant_id=merchant_id, buyer_refund_address=REFUND), headers=auth
    )
    assert (refused.status_code, refused.json()["error"]) == (422, "buyer_refund_address_unsupported")
    session = await pay.create(headers=auth, merchant_id=merchant_id)
    assert session["settlement_asset"] == "KAS" and session["deposit_address"] == MERCHANT_ADDRESS
    assert session["stablecoin_settlement"] is None
    confirmed = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "w4c-direct-kas")})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "settled" and confirmed.json()["stablecoin_settlement"] is None
    async with sessionmaker() as db:
        assert (await db.execute(select(StablecoinSettlement))).first() is None
    assert PAY_EVENTS  # subscribed to every pay.* event; the KAS flow queues no stablecoin event
    assert "pay.stablecoin_settled" not in await _events(sessionmaker, merchant_id)


# ---------------------------------------------------------------- payout-hash canonicalization (0x / bare-hex replay)

PAYOUT_HEX = "9f" * 32


class HashScriptedMock(MockSwapProvider):
    """The mock provider, reporting a scripted merchant payout hash spelling per swap order once it is finished."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(network="kaspa:testnet-10", rate=_rate, **kw)
        self.payout_hashes: dict[str, str] = {}

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        result = await super().get_order_status(swap_order_id=swap_order_id)
        forced = self.payout_hashes.get(swap_order_id)
        if forced is not None and result.merchant_stablecoin_tx_hash is not None:
            result = result.model_copy(update={"merchant_stablecoin_tx_hash": forced})
        return result


def _hash_mock(app: FastAPI) -> HashScriptedMock:
    mock = HashScriptedMock(steps_to_finish=2)
    app.state.swap_router = StablecoinSettlementRouter(
        settings=get_settings(), providers=[mock], oracle=GatewayRateOracleFeed(_rate)
    )
    return mock


async def _settled_payloads(maker: async_sessionmaker[AsyncSession], merchant_id: str) -> list[dict[str, Any]]:
    async with maker() as db:
        rows = await db.execute(
            select(WebhookEvent.payload).where(
                WebhookEvent.merchant_id == uuid.UUID(merchant_id),
                WebhookEvent.event_type == "pay.stablecoin_settled",
            )
        )
    return [row[0] for row in rows]


def test_canonical_payout_hash_per_rail() -> None:
    base, tron = StablecoinRail.BASE_USDC, StablecoinRail.TRON_USDT
    for spelling in (PAYOUT_HEX, "0x" + PAYOUT_HEX, "0X" + PAYOUT_HEX.upper(), PAYOUT_HEX.upper()):
        assert canonical_payout_hash(base, spelling) == "0x" + PAYOUT_HEX
        assert canonical_payout_hash(tron, spelling) == PAYOUT_HEX
        assert canonical_payout_hash("base:usdc", spelling) == "0x" + PAYOUT_HEX
    for bad in (
        "",
        "   ",
        "0x",
        "0x1234",
        "zz" * 32,
        "0x" + "g" * 64,
        PAYOUT_HEX + "00",
        " " + PAYOUT_HEX,
        "0x0x" + PAYOUT_HEX,
    ):
        for rail in (base, tron):
            with pytest.raises(MalformedPayoutHashError):
                canonical_payout_hash(rail, bad)


@pytest.mark.parametrize(
    ("asset", "chain", "rail", "first", "second", "canonical"),
    [
        pytest.param(
            "USDC", "base", StablecoinRail.BASE_USDC, "0x" + PAYOUT_HEX, PAYOUT_HEX, "0x" + PAYOUT_HEX, id="base"
        ),
        pytest.param(
            "USDT", "trc20", StablecoinRail.TRON_USDT, PAYOUT_HEX, "0X" + PAYOUT_HEX.upper(), PAYOUT_HEX, id="tron"
        ),
    ],
)
async def test_a_payout_hash_spelled_differently_cannot_settle_a_second_order(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    asset: str,
    chain: str,
    rail: StablecoinRail,
    first: str,
    second: str,
    canonical: str,
    legacy_tron_rail: None,
) -> None:
    mock = _hash_mock(app)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    arrival = _scripted(app, rail, "ok")
    merchant_id, auth = await _merchant(pay, sessionmaker)
    one = await _locked(pay, merchant_id, auth, asset, chain, order_id="ORD-first")
    two = await _locked(pay, merchant_id, auth, asset, chain, order_id="ORD-second")
    mock.payout_hashes[one["stablecoin_settlement"]["swap_order_id"]] = first
    mock.payout_hashes[two["stablecoin_settlement"]["swap_order_id"]] = second
    await _bind(pay, one, _txid(f"replay-1-{rail.value}"))
    poller = _poller(app, sessionmaker)
    assert (await poller.poll_once()).finished == 1

    settled = await _row(sessionmaker, one["stablecoin_settlement"]["settlement_id"])
    assert settled.status == "finished" and settled.merchant_stablecoin_tx_hash == canonical
    assert arrival.calls[-1]["tx_hash"] == canonical  # the destination chain is asked about the canonical hash
    assert settled.receipt_proof is not None
    assert settled.receipt_proof["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] == canonical
    payloads = await _settled_payloads(sessionmaker, merchant_id)
    assert [p["data"]["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] for p in payloads] == [canonical]

    await _bind(pay, two, _txid(f"replay-2-{rail.value}"))
    report = await poller.poll_once()
    assert (report.polled, report.finished, report.failed) == (1, 0, 1)
    replay = await _row(sessionmaker, two["stablecoin_settlement"]["settlement_id"])
    assert (replay.status, replay.error_code) == ("failed", DUPLICATE_PAYOUT_TX_HASH)
    assert replay.merchant_stablecoin_tx_hash is None and replay.receipt_proof is None and replay.settled_at is None
    order = await _order(sessionmaker, two["session_id"])
    assert order.reconciliation_status != "stablecoin_settled" and order.settlement_tx_hash is None
    assert len(await _settled_payloads(sessionmaker, merchant_id)) == 1  # no second webhook
    async with sessionmaker() as db:
        hashes = (await db.execute(select(StablecoinSettlement.merchant_stablecoin_tx_hash))).scalars().all()
    assert sorted(h for h in hashes if h is not None) == [canonical]


@pytest.mark.parametrize("bad", ["0x1234", "zz" * 32, "0x" + "g" * 64, "", "   ", PAYOUT_HEX + "00"])
@pytest.mark.parametrize(("asset", "chain", "payout", "rail"), RAILS)
async def test_a_malformed_payout_hash_fails_closed_as_a_provider_mismatch(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    asset: str,
    chain: str,
    payout: str,
    rail: StablecoinRail,
    bad: str,
    legacy_tron_rail: None,
) -> None:
    mock = _hash_mock(app)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    arrival = _scripted(app, rail, "ok")
    merchant_id, auth = await _merchant(pay, sessionmaker)
    session = await _locked(pay, merchant_id, auth, asset, chain)
    mock.payout_hashes[session["stablecoin_settlement"]["swap_order_id"]] = bad
    await _bind(pay, session, _txid(f"malformed-{rail.value}-{bad}"))
    report = await _poller(app, sessionmaker).poll_once()
    assert (report.polled, report.failed, report.finished) == (1, 1, 0)
    row = await _row(sessionmaker, session["stablecoin_settlement"]["settlement_id"])
    assert (row.status, row.error_code) == ("failed", PROVIDER_STATUS_MISMATCH)
    assert row.merchant_stablecoin_tx_hash is None and row.receipt_proof is None and row.settled_at is None
    assert arrival.calls == []  # never verified, never stored
    order = await _order(sessionmaker, session["session_id"])
    assert order.reconciliation_status != "stablecoin_settled" and order.settlement_tx_hash is None
    assert await _events(sessionmaker, merchant_id) == ["pay.kas_confirmed"]


# ---------------------------------------------------------------- Round 1 QA fixes


async def _get_session(pay: PayHarness, session_id: str) -> dict[str, Any]:
    response = await pay.client.get(f"/v1/pay/sessions/{session_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_m1_hosted_session_status_follows_the_settlement_lifecycle(
    pay: PayHarness, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    _mock_router(app, steps_to_finish=2)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth = await _merchant(pay, sessionmaker)
    poller = _poller(app, sessionmaker)

    # Bound, destination check still pending (sending / destination_unconfirmed): processing, never settled.
    pending = await _locked(pay, merchant_id, auth, order_id="ORD-m1-pending")
    assert pending["status"] == "pending"
    _scripted(app, StablecoinRail.BASE_USDC, "pending", "ok")
    bound = await _bind(pay, pending, _txid("m1-pending"))
    assert (bound["status"], bound["reconciliation_status"]) == ("processing", "kas_confirmed")
    await poller.poll_once()
    row = await _row(sessionmaker, pending["stablecoin_settlement"]["settlement_id"])
    assert (row.status, row.error_code) == ("sending", DESTINATION_UNCONFIRMED)
    read = await _get_session(pay, pending["session_id"])
    assert read["status"] == "processing" and read["status"] != "settled"
    assert read["reconciliation_status"] == "kas_confirmed" and read["settled_at"] is None
    # L2: the unverified payout hash is not exposed while the destination check is pending.
    assert row.merchant_stablecoin_tx_hash is not None
    assert read["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] is None
    settlement_get = await pay.client.get(
        f"/v1/pay/stablecoin/settlements/{pending['stablecoin_settlement']['settlement_id']}", headers=auth
    )
    assert settlement_get.status_code == 200 and settlement_get.json()["merchant_stablecoin_tx_hash"] is None
    exported, line = await _export(pay, auth, pending["session_id"])
    assert exported["merchant_stablecoin_tx_hash"] is None and line["merchant_stablecoin_tx_hash"] == ""
    assert exported["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] is None

    # Next poll: verified -> finished -> settled, and the payout hash becomes visible everywhere.
    await poller.poll_once()
    read = await _get_session(pay, pending["session_id"])
    row = await _row(sessionmaker, pending["stablecoin_settlement"]["settlement_id"])
    assert row.status == "finished"
    assert (read["status"], read["reconciliation_status"]) == ("settled", "stablecoin_settled")
    assert read["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] == row.merchant_stablecoin_tx_hash
    settlement_get = await pay.client.get(
        f"/v1/pay/stablecoin/settlements/{pending['stablecoin_settlement']['settlement_id']}", headers=auth
    )
    assert settlement_get.json()["merchant_stablecoin_tx_hash"] == row.merchant_stablecoin_tx_hash
    exported, line = await _export(pay, auth, pending["session_id"])
    assert exported["merchant_stablecoin_tx_hash"] == row.merchant_stablecoin_tx_hash
    assert line["merchant_stablecoin_tx_hash"] == row.merchant_stablecoin_tx_hash

    # Destination verification fails (wrong recipient): failed, never settled.
    failing = await _locked(pay, merchant_id, auth, order_id="ORD-m1-failed")
    _scripted(app, StablecoinRail.BASE_USDC, "wrong_recipient")
    await _bind(pay, failing, _txid("m1-failed"))
    await poller.poll_once()
    row = await _row(sessionmaker, failing["stablecoin_settlement"]["settlement_id"])
    assert (row.status, row.error_code) == ("failed", DESTINATION_VERIFICATION_FAILED)
    read = await _get_session(pay, failing["session_id"])
    assert read["status"] == "failed" and read["status"] != "settled"
    assert read["reconciliation_status"] == "needs_reconciliation" and read["settled_at"] is None
    assert read["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] is None

    # The provider refunds the swap: refunded, never settled.
    refunded = await _locked(pay, merchant_id, auth, order_id="ORD-m1-refunded")
    await _bind(pay, refunded, _txid("m1-refunded"))
    async with sessionmaker() as db:
        await db.execute(
            update(StablecoinSettlement)
            .where(StablecoinSettlement.id == uuid.UUID(refunded["stablecoin_settlement"]["settlement_id"]))
            .values(status="refunded", error_code="provider_refunded")
        )
        await db.commit()
    read = await _get_session(pay, refunded["session_id"])
    assert read["status"] == "refunded" and read["reconciliation_status"] == "needs_reconciliation"

    # A bound settlement that ends expired: expired.
    expired = await _locked(pay, merchant_id, auth, order_id="ORD-m1-expired")
    await _bind(pay, expired, _txid("m1-expired"))
    async with sessionmaker() as db:
        await db.execute(
            update(StablecoinSettlement)
            .where(StablecoinSettlement.id == uuid.UUID(expired["stablecoin_settlement"]["settlement_id"]))
            .values(status="expired")
        )
        await db.commit()
    assert (await _get_session(pay, expired["session_id"]))["status"] == "expired"

    # Direct-KAS checkout is untouched: pending, then settled.
    kas = await pay.create(headers=auth, merchant_id=merchant_id)
    assert kas["status"] == "pending"
    confirmed = await pay.confirm(kas["session_id"], {"txid": pay.pay(kas, "m1-direct-kas")})
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "settled"


async def test_l1_a_losing_confirm_never_overwrites_the_mock_payin_record(
    pay: PayHarness, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    mock = _mock_router(app, steps_to_finish=4)
    buyer = FakeVerifier(redis)
    app.state.swap_buyer_verifier = buyer
    merchant_id, auth = await _merchant(pay, sessionmaker)
    session = await _locked(pay, merchant_id, auth)
    swap_order_id = session["stablecoin_settlement"]["swap_order_id"]
    winner = _txid("l1-winner")
    bound = await _bind(pay, session, winner)
    assert bound["stablecoin_settlement"]["buyer_kas_txid"] == winner
    assert mock._buyer_txids[swap_order_id] == winner

    # A losing confirm with another txid (and a garbage one) answers with the stored state and records nothing.
    for loser in (_txid("l1-loser"), "not-a-txid"):
        response = await pay.confirm(session["session_id"], {"txid": loser})
        assert response.status_code in {200, 422}, response.text
        assert mock._buyer_txids[swap_order_id] == winner
    assert (await _row(sessionmaker, session["stablecoin_settlement"]["settlement_id"])).buyer_kas_txid == winner

    # A rejected confirm on a fresh settlement (verification fails) leaves no payin record behind either.
    other = await _locked(pay, merchant_id, auth, order_id="ORD-l1-rejected")
    other_order = other["stablecoin_settlement"]["swap_order_id"]
    buyer.error = PaymentVerificationError("invalid_payment", "wrong outputs")
    rejected = await pay.confirm(other["session_id"], {"txid": _txid("l1-rejected")})
    assert rejected.status_code == 422
    assert other_order not in mock._buyer_txids
    buyer.error = None


async def test_n5_repeated_confirm_of_a_bound_session_does_not_poll_the_provider(
    pay: PayHarness, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    mock = _mock_router(app, steps_to_finish=4)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth = await _merchant(pay, sessionmaker)
    session = await _locked(pay, merchant_id, auth)
    swap_order_id = session["stablecoin_settlement"]["swap_order_id"]
    txid = _txid("n5")
    await _bind(pay, session, txid)
    polls = mock.polls(swap_order_id)
    for _ in range(3):
        again = await pay.confirm(session["session_id"], {"txid": txid})
        assert again.status_code == 200 and again.json()["status"] == "processing"
        assert again.json()["stablecoin_settlement"]["status"] == "confirming"
    assert mock.polls(swap_order_id) == polls


async def test_n3_mock_payout_is_registered_under_its_canonical_hash() -> None:
    verifier = Tn10MockDestinationVerifier()
    bare = "7e" * 32
    reported = SwapOrderResult.model_validate(
        {
            "provider": "mock",
            "swap_order_id": "o-n3",
            "rail": StablecoinRail.TRON_USDT,
            "deposit_address": mock_deposit_address(),
            "deposit_amount_sompi": 1_000,
            "expected_payout_amount": Decimal("10"),
            "payout_address": TRON_PAYOUT,
            "refund_address": REFUND,
            "rate_id": "r",
            "valid_until": datetime.now(UTC) + timedelta(minutes=10),
            "status": SwapOrderStatus.FINISHED,
            "raw_status": "finished",
            "merchant_stablecoin_tx_hash": "0x" + bare.upper(),
        }
    )
    ok = await verifier.check(
        rail=StablecoinRail.TRON_USDT,
        provider="mock",
        tx_hash=bare,
        recipient=TRON_PAYOUT,
        amount_usd=Decimal("10"),
        reported=reported,
    )
    assert ok.verified


async def test_n1_a_bad_poller_env_refuses_startup_and_still_closes_everything(
    monkeypatch: pytest.MonkeyPatch,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(
        webhook_dispatcher_enabled="false",
        ledger_worker_enabled="false",
        prepaid_debit_sweeper_enabled="false",
        reputation_job_enabled="false",
        node_health_job_enabled="false",
        channels_enabled="false",
    )
    monkeypatch.setenv("SWAP_POLLER_INTERVAL_SECONDS", "soon")

    async def ok(*_args: Any) -> None:
        return None

    class _Redis(_Closable):
        async def aclose(self) -> None:
            self.closed = True

    class _Engine(_LifespanEngine):
        stopped = False

        async def stop(self) -> None:
            self.stopped = True

    fake_redis, db, engine = _Redis(), _Closable(), _Engine()
    monkeypatch.setattr(app_main, "check_database_schema", ok)
    monkeypatch.setattr(app_main, "verify_chain_markers", ok)
    monkeypatch.setattr(app_main, "get_sessionmaker", lambda: sessionmaker)
    monkeypatch.setattr(app_main.Redis, "from_url", lambda *args, **kwargs: fake_redis)
    monkeypatch.setattr(app_main, "kaspa_engine", engine)
    monkeypatch.setattr(app_main, "db_engine", db)
    application = app_main.create_app()
    with pytest.raises(ValueError, match="SWAP_POLLER_INTERVAL_SECONDS"):
        async with application.router.lifespan_context(application):
            pytest.fail("startup must refuse a malformed SWAP_POLLER_INTERVAL_SECONDS")
    assert engine.stopped and db.closed and fake_redis.closed


# ---------------------------------------------------------------- kaspa:mainnet live usdc:base checkout


async def test_mainnet_live_usdc_base_checkout_uses_mainnet_kaspa_addresses(
    pay: PayHarness,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kaspa import PrivateKey

    import app.pay_checkout as pay_checkout_module
    import app.pay_routes as pay_routes_module

    treasury = PrivateKey("0f" * 32).to_address("mainnet").to_string()
    refund = PrivateKey("0e" * 32).to_address("mainnet").to_string()
    mainnet = get_settings().model_copy(
        update={"kaspa_network": "kaspa:mainnet", "kasgate_treasury_address": treasury, "swap_enabled": True}
    )
    monkeypatch.setattr(pay_checkout_module, "get_settings", lambda: mainnet)
    monkeypatch.setattr(pay_routes_module, "get_settings", lambda: mainnet)
    mock = MockSwapProvider(network="kaspa:testnet-10", rate=_rate)
    mock.deposit_address = PrivateKey("0d" * 32).to_address("mainnet").to_string()
    app.state.swap_router = StablecoinSettlementRouter(
        settings=mainnet, providers=[mock], oracle=GatewayRateOracleFeed(_rate)
    )
    pay.use_network("kaspa:mainnet")
    merchant_id, auth = await _merchant(pay, sessionmaker)
    testnet_refund = await _checkout(pay, merchant_id, auth)  # REFUND is a kaspatest: address
    assert testnet_refund.status_code == 422, testnet_refund.text
    created = await _checkout(pay, merchant_id, auth, buyer_refund_address=refund)
    assert created.status_code == 201, created.text
    session = created.json()
    assert session["network"] == "kaspa:mainnet" and session["demo"] is False
    settlement = session["stablecoin_settlement"]
    assert settlement["buyer_refund_address"] == refund
    assert settlement["deposit_address"] == mock.deposit_address
    assert settlement["deposit_address"].startswith("kaspa:") and settlement["treasury_address"] == treasury
    assert settlement["merchant_payout_address"].lower() == USDC_PAYOUT.lower()
