"""Direct KAS on-chain auto-confirm tests for GET /v1/pay/sessions/{id} and GET /v1/pos/charges/{id}."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import pay_checkout
from app.models import PayLink, PayOrder, WebhookEvent
from app.pay_checkout import (
    MAX_BASELINE_TXIDS,
    PaySession,
    get_l1_verifier,
    get_pay_engine,
    session_key,
    session_scan_key,
    shim_verify_pay_l1_settlement,
    txid_lock_key,
)
from tests.conftest import MERCHANT_ADDRESS, bearer, seed_endpoint
from tests.test_pay_checkout import STUB_DAA, PayHarness, _tx, pay  # noqa: F401


class FakeUtxoEngine:
    """In-memory Kaspa UTXO engine for testing direct KAS auto-confirm end-to-end."""

    def __init__(self, daa: int = STUB_DAA) -> None:
        self.daa = daa
        self.utxos: dict[str, list[dict[str, Any]]] = {}
        self.utxo_calls: list[str] = []
        self.utxo_error: Exception | None = None
        self.delay_seconds: float = 0.0

    async def virtual_daa_score(self) -> int:
        return self.daa

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        self.utxo_calls.append(address)
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.utxo_error is not None:
            raise self.utxo_error
        return list(self.utxos.get(address, []))

    def add_utxo(
        self,
        address: str,
        txid: str,
        amount_sompi: int,
        *,
        daa: int = STUB_DAA,
        index: int = 0,
    ) -> None:
        self.utxos.setdefault(address, []).append(
            {
                "outpoint": {"transactionId": txid, "index": index},
                "utxoEntry": {"amount": str(amount_sompi), "blockDaaScore": str(daa)},
            }
        )


def _wire_utxo_engine(pay: PayHarness, engine: FakeUtxoEngine) -> None:
    pay.app.dependency_overrides[get_pay_engine] = lambda: engine
    pay.app.dependency_overrides[get_l1_verifier] = lambda: shim_verify_pay_l1_settlement
    # Payment-link and POS session creation read the engine from app.state directly.
    pay.app.state.engine = engine


def _unwire_utxo_engine(pay: PayHarness) -> None:
    pay.app.dependency_overrides.pop(get_pay_engine, None)
    pay.app.state.engine = pay.engine


# ---------------------------------------------------------------- (a) Full end-to-end auto-confirm


async def test_get_session_auto_confirms_and_records_receipt_order_feed_link_webhooks(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        seed = await seed_endpoint(sessionmaker, slug="auto-confirm-e2e", address=MERCHANT_ADDRESS)
        auth = bearer(seed.api_key)

        hook = await pay.client.post(
            "/v1/webhooks",
            json={
                "url": "https://hooks.example.com/auto",
                "event_types": ["payment.confirmed", "settlement.completed"],
            },
            headers=auth,
        )
        assert hook.status_code == 201, hook.text

        link_resp = await pay.client.post(
            "/v1/pay/links",
            json={
                "title": "Single-Use Coffee",
                "amount_mode": "fixed",
                "fiat_amount": "1.25",
                "slug": "auto-confirm-coffee",
                "reusable": False,
            },
            headers=auth,
        )
        assert link_resp.status_code == 201, link_resp.text
        link = link_resp.json()

        sess_resp = await pay.client.post(f"/v1/pay/links/public/{link['slug']}/sessions", json={})
        assert sess_resp.status_code == 201, sess_resp.text
        session = sess_resp.json()
        assert session["status"] == "pending"
        assert session["display_state"] == "ready_to_pay"
        assert "baseline_txids" not in session

        txid = _tx("e2e-kas-payment")
        # Split across two UTXO outputs of the same tx to verify aggregation by transactionId.
        half = session["quoted_sompi"] // 2
        rest = session["quoted_sompi"] - half
        engine.add_utxo(session["deposit_address"], txid, half, daa=STUB_DAA, index=0)
        engine.add_utxo(session["deposit_address"], txid, rest, daa=STUB_DAA + 1, index=1)

        polled = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert polled.status_code == 200, polled.text
        body = polled.json()
        assert body["status"] == "settled"
        assert body["display_state"] == "confirmed"
        assert body["txid"] == txid
        assert body["receipt"] is not None
        assert "baseline_txids" not in body

        # Receipt is immediately live at /v1/receipts/{txid}.
        receipt_resp = await pay.client.get(f"/v1/receipts/{txid}")
        assert receipt_resp.status_code == 200, receipt_resp.text
        assert receipt_resp.json()["txid"] == txid

        # Public feed includes the settled order.
        feed_resp = await pay.client.get("/v1/public/feed")
        assert feed_resp.status_code == 200, feed_resp.text
        feed_items = feed_resp.json()["items"]
        assert any(item["txid"] == txid for item in feed_items)

        # Postgres order persisted, single-use link completed, webhooks enqueued.
        async with sessionmaker() as db:
            order = (
                await db.execute(select(PayOrder).where(PayOrder.session_id == session["session_id"]))
            ).scalar_one()
            assert order.status == "settled"
            assert order.reconciliation_status == "reconciled"
            assert order.kas_tx_id == txid

            link_row = await db.get(PayLink, uuid.UUID(link["id"]))
            assert link_row is not None
            assert link_row.completed_at is not None

            event_types = list(
                (
                    await db.execute(
                        select(WebhookEvent.event_type).where(WebhookEvent.merchant_id == seed.merchant_id)
                    )
                ).scalars()
            )
            assert "payment.confirmed" in event_types
            assert "settlement.completed" in event_types
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (b) Baseline UTXOs & older DAA ignored


async def test_baseline_utxos_and_older_daa_never_auto_confirm(pay: PayHarness) -> None:
    engine = FakeUtxoEngine(daa=STUB_DAA)
    _wire_utxo_engine(pay, engine)
    try:
        old_tx = _tx("preexisting-utxo")
        # Even if a pre-existing UTXO is already on the address at session creation, it must never confirm.
        engine.add_utxo(MERCHANT_ADDRESS, old_tx, 125_000_000, daa=STUB_DAA)

        session = await pay.create(amount_usd="12.50", settlement_address=MERCHANT_ADDRESS)
        # Force the pre-existing UTXO to match the session's exact quoted_sompi to prove baseline_txids blocks it.
        engine.utxos[MERCHANT_ADDRESS] = [
            {
                "outpoint": {"transactionId": old_tx, "index": 0},
                "utxoEntry": {"amount": str(session["quoted_sompi"]), "blockDaaScore": str(STUB_DAA + 5)},
            }
        ]
        # Also add a non-baseline UTXO with an older blockDaaScore < created_at_daa.
        predating_tx = _tx("predating-daa-utxo")
        engine.add_utxo(MERCHANT_ADDRESS, predating_tx, session["quoted_sompi"], daa=STUB_DAA - 1)

        polled = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert polled.status_code == 200
        assert polled.json()["status"] == "pending"
        assert polled.json()["display_state"] == "ready_to_pay"

        # Refreshing the quote preserves baseline_txids.
        refreshed = await pay.client.post(f"/v1/pay/sessions/{session['session_id']}/refresh")
        assert refreshed.status_code == 200, refreshed.text
        raw = await pay.redis.get(session_key(session["session_id"]))
        stored = PaySession.model_validate(json.loads(raw))
        assert old_tx in stored.baseline_txids
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (c) Already-claimed txid ignored


async def test_already_claimed_txid_is_ignored_for_second_session(pay: PayHarness) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        session1 = await pay.create(amount_usd="5.00", settlement_address=MERCHANT_ADDRESS)
        session2 = await pay.create(amount_usd="5.00", settlement_address=MERCHANT_ADDRESS)

        claimed_tx = _tx("already-claimed")
        engine.add_utxo(MERCHANT_ADDRESS, claimed_tx, session2["quoted_sompi"], daa=STUB_DAA + 1)
        # Mark claimed_tx as already locked by session1 in Redis.
        await pay.redis.set(txid_lock_key(claimed_tx), session1["session_id"])

        polled = await pay.client.get(f"/v1/pay/sessions/{session2['session_id']}")
        assert polled.status_code == 200
        assert polled.json()["status"] == "pending"
        assert polled.json()["display_state"] == "ready_to_pay"
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (d) Exact match preferred over larger UTXO


async def test_exact_amount_match_preferred_over_larger_utxo_on_shared_address(pay: PayHarness) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        small_session = await pay.create(amount_usd="5.00", settlement_address=MERCHANT_ADDRESS)
        large_session = await pay.create(amount_usd="10.00", settlement_address=MERCHANT_ADDRESS)
        assert large_session["quoted_sompi"] > small_session["quoted_sompi"]

        large_tx = _tx("large-session-tx")
        small_tx = _tx("small-session-tx")
        # Deliberately place the larger UTXO FIRST in the RPC list with an earlier DAA score.
        engine.add_utxo(MERCHANT_ADDRESS, large_tx, large_session["quoted_sompi"], daa=STUB_DAA)
        engine.add_utxo(MERCHANT_ADDRESS, small_tx, small_session["quoted_sompi"], daa=STUB_DAA + 1)

        small_poll = await pay.client.get(f"/v1/pay/sessions/{small_session['session_id']}")
        assert small_poll.status_code == 200
        assert small_poll.json()["status"] == "settled"
        assert small_poll.json()["txid"] == small_tx

        large_poll = await pay.client.get(f"/v1/pay/sessions/{large_session['session_id']}")
        assert large_poll.status_code == 200
        assert large_poll.json()["status"] == "settled"
        assert large_poll.json()["txid"] == large_tx
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (e) Underpaid UTXO not confirmed


async def test_underpaid_utxo_is_not_confirmed(pay: PayHarness) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        session = await pay.create(amount_usd="8.00", settlement_address=MERCHANT_ADDRESS)
        underpaid_tx = _tx("underpaid-tx")
        engine.add_utxo(MERCHANT_ADDRESS, underpaid_tx, session["quoted_sompi"] - 1, daa=STUB_DAA + 1)

        polled = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert polled.status_code == 200
        assert polled.json()["status"] == "pending"
        assert polled.json()["display_state"] == "ready_to_pay"
        assert pay.executions == 0
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (f) RPC error fails open


@pytest.mark.parametrize("exc", [RuntimeError("kaspa node unreachable"), TimeoutError()])
async def test_rpc_error_fails_open_without_500(pay: PayHarness, exc: Exception) -> None:
    engine = FakeUtxoEngine()
    engine.utxo_error = exc
    _wire_utxo_engine(pay, engine)
    try:
        # create_session fails open on baseline snapshot error.
        session = await pay.create(amount_usd="3.00", settlement_address=MERCHANT_ADDRESS)
        assert session["status"] == "pending"

        # get_session fails open on UTXO scan error and returns 200 open session.
        polled = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert polled.status_code == 200
        assert polled.json()["status"] == "pending"
        assert polled.json()["display_state"] == "ready_to_pay"
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (g) POS charge poll auto-confirms


async def test_pos_charge_poll_auto_confirms_end_to_end(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        seed = await seed_endpoint(sessionmaker, slug="pos-auto-confirm", address=MERCHANT_ADDRESS)
        owner_auth = bearer(seed.api_key)

        pin_resp = await pay.client.post("/v1/pos/pins", json={"label": "Counter 1", "pin": "7391"}, headers=owner_auth)
        assert pin_resp.status_code == 201, pin_resp.text

        unlock_resp = await pay.client.post(
            "/v1/pos/unlock", json={"merchant_id": str(seed.merchant_id), "pin": "7391"}
        )
        assert unlock_resp.status_code == 200, unlock_resp.text
        pos_auth = {"Authorization": f"Bearer {unlock_resp.json()['pos_token']}"}

        charge_resp = await pay.client.post(
            "/v1/pos/charges",
            json={"fiat_amount": "2.50", "settlement_asset": "KAS", "item_label": "Espresso"},
            headers=pos_auth,
        )
        assert charge_resp.status_code == 201, charge_resp.text
        charge = charge_resp.json()
        assert charge["status"] == "pending"

        txid = _tx("pos-kas-payment")
        engine.add_utxo(charge["deposit_address"], txid, charge["quoted_sompi"], daa=STUB_DAA + 2)

        polled = await pay.client.get(f"/v1/pos/charges/{charge['session_id']}", headers=pos_auth)
        assert polled.status_code == 200, polled.text
        body = polled.json()
        assert body["status"] == "settled"
        assert body["display_state"] == "confirmed"
        assert body["txid"] == txid

        receipt_resp = await pay.client.get(f"/v1/receipts/{txid}")
        assert receipt_resp.status_code == 200

        today_resp = await pay.client.get("/v1/pos/receipts/today", headers=pos_auth)
        assert today_resp.status_code == 200, today_resp.text
        receipts = today_resp.json()["receipts"]
        assert any(r["session_id"] == charge["session_id"] and r["kaspa_tx_hash"] == txid for r in receipts)
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (h) Cooldown throttle


async def test_cooldown_throttle_prevents_rpc_hammering(pay: PayHarness) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        session = await pay.create(amount_usd="4.00", settlement_address=MERCHANT_ADDRESS)
        baseline_calls = len(engine.utxo_calls)

        for _ in range(5):
            resp = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
            assert resp.status_code == 200
            assert resp.json()["status"] == "pending"

        # Exactly 1 UTXO scan occurred across all 5 rapid polls within the 2s cooldown.
        assert len(engine.utxo_calls) - baseline_calls == 1

        # Once the cooldown key expires/clears and the payment arrives, the next poll confirms.
        await pay.redis.delete(session_scan_key(session["session_id"]))
        txid = _tx("after-cooldown")
        engine.add_utxo(session["deposit_address"], txid, session["quoted_sompi"], daa=STUB_DAA + 3)

        confirmed = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert confirmed.status_code == 200
        assert confirmed.json()["status"] == "settled"
        assert confirmed.json()["txid"] == txid
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (i) Concurrent poll race


async def test_concurrent_polls_never_500_and_settle_once(pay: PayHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeUtxoEngine()
    engine.delay_seconds = 0.02
    _wire_utxo_engine(pay, engine)
    try:
        session = await pay.create(amount_usd="6.00", settlement_address=MERCHANT_ADDRESS)
        txid = _tx("concurrent-race-tx")
        engine.add_utxo(session["deposit_address"], txid, session["quoted_sompi"], daa=STUB_DAA + 1)

        # Even if multiple polls enter _maybe_auto_confirm_kas_session concurrently (e.g. cooldown bypassed),
        # session lock + txid lock guarantee exactly one settlement and zero 500s.
        original_scan_key = pay_checkout.session_scan_key
        counter = 0

        def unique_scan_key(sid: str) -> str:
            nonlocal counter
            counter += 1
            return f"{original_scan_key(sid)}:{counter}"

        monkeypatch.setattr(pay_checkout, "session_scan_key", unique_scan_key)

        responses = await asyncio.gather(
            *(pay.client.get(f"/v1/pay/sessions/{session['session_id']}") for _ in range(6))
        )
        assert all(r.status_code == 200 for r in responses), [r.status_code for r in responses]
        assert pay.executions == 1

        final = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert final.status_code == 200
        assert final.json()["status"] == "settled"
        assert final.json()["txid"] == txid
    finally:
        _unwire_utxo_engine(pay)


# ---------------------------------------------------------------- (M1) incomplete baseline requires a newer DAA score


async def _stored(pay: PayHarness, session_id: str) -> PaySession:
    raw = await pay.redis.get(session_key(session_id))
    return PaySession.model_validate(json.loads(raw))


async def _status_after_poll(pay: PayHarness, session_id: str) -> dict[str, Any]:
    await pay.redis.delete(session_scan_key(session_id))
    resp = await pay.client.get(f"/v1/pay/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()
    return data


@pytest.mark.parametrize("old_daa", [STUB_DAA, 0, None])
async def test_incomplete_baseline_from_snapshot_failure_rejects_equal_or_missing_daa(
    pay: PayHarness, old_daa: int | None
) -> None:
    engine = FakeUtxoEngine()
    engine.utxo_error = RuntimeError("node unavailable at creation")
    _wire_utxo_engine(pay, engine)
    try:
        session = await pay.create(amount_usd="7.00", settlement_address=MERCHANT_ADDRESS)
        stored = await _stored(pay, session["session_id"])
        assert stored.baseline_txids == [] and stored.baseline_complete is False
        assert stored.created_at_daa == STUB_DAA
        engine.utxo_error = None

        old_tx = _tx(f"incomplete-old-{old_daa}")
        entry: dict[str, Any] = {
            "outpoint": {"transactionId": old_tx, "index": 0},
            "utxoEntry": {"amount": str(session["quoted_sompi"])},
        }
        if old_daa is not None:
            entry["utxoEntry"]["blockDaaScore"] = str(old_daa)
        engine.utxos[MERCHANT_ADDRESS] = [entry]

        body = await _status_after_poll(pay, session["session_id"])
        assert body["status"] == "pending" and body["display_state"] == "ready_to_pay"
        assert pay.executions == 0

        new_tx = _tx("incomplete-new")
        engine.add_utxo(MERCHANT_ADDRESS, new_tx, session["quoted_sompi"], daa=STUB_DAA + 1)
        body = await _status_after_poll(pay, session["session_id"])
        assert body["status"] == "settled" and body["txid"] == new_tx
    finally:
        _unwire_utxo_engine(pay)


@pytest.mark.parametrize("created_daa", [None, 0])
async def test_incomplete_baseline_without_daa_floor_never_auto_confirms(
    pay: PayHarness, created_daa: int | None
) -> None:
    engine = FakeUtxoEngine()
    engine.utxo_error = RuntimeError("node unavailable at creation")
    _wire_utxo_engine(pay, engine)
    try:
        session = await pay.create(amount_usd="7.00", settlement_address=MERCHANT_ADDRESS)
        stored = await _stored(pay, session["session_id"])
        await pay.redis.set(
            session_key(session["session_id"]),
            stored.model_copy(update={"created_at_daa": created_daa}).model_dump_json(),
            ex=3600,
        )
        engine.utxo_error = None
        calls_before = len(engine.utxo_calls)
        engine.add_utxo(MERCHANT_ADDRESS, _tx("no-floor"), session["quoted_sompi"], daa=STUB_DAA + 50)

        body = await _status_after_poll(pay, session["session_id"])
        assert body["status"] == "pending"
        assert len(engine.utxo_calls) == calls_before
        assert pay.executions == 0
    finally:
        _unwire_utxo_engine(pay)


async def test_truncated_baseline_rejects_equal_daa_and_accepts_newer_daa(pay: PayHarness) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        old_txs = [_tx(f"truncated-{i}") for i in range(MAX_BASELINE_TXIDS + 1)]
        for txid in old_txs:
            engine.add_utxo(MERCHANT_ADDRESS, txid, 1_000_000, daa=STUB_DAA)
        truncated_tx = old_txs[-1]

        session = await pay.create(amount_usd="7.00", settlement_address=MERCHANT_ADDRESS)
        stored = await _stored(pay, session["session_id"])
        assert len(stored.baseline_txids) == MAX_BASELINE_TXIDS
        assert stored.baseline_complete is False

        engine.utxos[MERCHANT_ADDRESS] = [
            {
                "outpoint": {"transactionId": truncated_tx, "index": 0},
                "utxoEntry": {"amount": str(session["quoted_sompi"]), "blockDaaScore": str(STUB_DAA)},
            }
        ]
        body = await _status_after_poll(pay, session["session_id"])
        assert body["status"] == "pending"

        new_tx = _tx("truncated-new")
        engine.add_utxo(MERCHANT_ADDRESS, new_tx, session["quoted_sompi"], daa=STUB_DAA + 1)
        body = await _status_after_poll(pay, session["session_id"])
        assert body["status"] == "settled" and body["txid"] == new_tx
    finally:
        _unwire_utxo_engine(pay)


async def test_complete_baseline_is_recorded_and_preserved_on_refresh(pay: PayHarness) -> None:
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    try:
        engine.add_utxo(MERCHANT_ADDRESS, _tx("complete-old"), 1_000_000, daa=STUB_DAA)
        session = await pay.create(amount_usd="7.00", settlement_address=MERCHANT_ADDRESS)
        assert "baseline_complete" not in session
        stored = await _stored(pay, session["session_id"])
        assert stored.baseline_complete is True
        refreshed = await pay.client.post(f"/v1/pay/sessions/{session['session_id']}/refresh")
        assert refreshed.status_code == 200, refreshed.text
        assert "baseline_complete" not in refreshed.json()
        assert (await _stored(pay, session["session_id"])).baseline_complete is True
    finally:
        _unwire_utxo_engine(pay)
