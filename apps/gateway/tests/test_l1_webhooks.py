"""Real-time Kaspa L1 webhooks tests: migration 0037, CRUD, SSRF, billing (402 + prepaid), watcher, HMAC, retries."""

from __future__ import annotations

import asyncio
import sys
import types
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from alembic import command
from kaspa import NetworkType, PrivateKey
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.kaspa_types import payer_public_key
from app.l1_webhooks import (
    L1_EVENT_HEADER,
    deliver_due_l1_webhooks,
    poll_l1_subscriptions_once,
)
from app.models import L1WebhookDelivery, L1WebhookSubscription, Merchant, PrepaidBalance
from app.schemas import (
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    WEBHOOK_DELIVERY_ID_HEADER,
    WEBHOOK_NETWORK_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    PaymentRequired,
)
from app.security import generate_api_key, hash_api_key
from app.webhooks import verify_signature
from tests.conftest import (
    PAYER_KEY,
    TREASURY,
    PgServer,
    StubEngine,
    WebhookReceiver,
    alembic_config,
    bearer,
    make_signature_header,
)

TN10_ADDR = TREASURY
MAINNET_ADDR = PrivateKey(PAYER_KEY.to_string()).to_address(NetworkType.Mainnet).to_string()
PAYER_TN10_ADDR = PAYER_KEY.to_address(NetworkType.Testnet).to_string()


async def _make_merchant(maker: async_sessionmaker[AsyncSession]) -> tuple[uuid.UUID, str]:
    key = generate_api_key()
    merchant = Merchant(
        display_name="L1 Merchant",
        api_key_hash=hash_api_key(key),
        email=f"{uuid.uuid4().hex}@example.com",
        email_verified_at=datetime.now(UTC),
    )
    async with maker() as session:
        session.add(merchant)
        await session.commit()
        return merchant.id, key


async def _fund_prepaid(
    maker: async_sessionmaker[AsyncSession],
    merchant_id: uuid.UUID,
    amount_sompi: int,
    *,
    payer_address: str = PAYER_TN10_ADDR,
) -> PrepaidBalance:
    pubkey = payer_public_key(payer_address)
    assert pubkey is not None
    bal = PrepaidBalance(
        merchant_id=merchant_id,
        payer_address=payer_address,
        payer_public_key=pubkey,
        balance_sompi=amount_sompi,
        deposited_sompi=amount_sompi,
        debited_sompi=0,
        refunded_sompi=0,
        expired_sompi=0,
        refund_hold_sompi=0,
        credited_sompi=0,
        credit_balance_sompi=0,
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    async with maker() as session:
        session.add(bal)
        await session.commit()
        await session.refresh(bal)
        return bal


class _StubUtxoItem(dict[str, Any]):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        for k, v in kwargs.items():
            setattr(self, k, v)


def _install_stub_inspector(monkeypatch: pytest.MonkeyPatch, diff_fn: Any) -> None:
    mod = types.ModuleType("app.kaspa_l1_inspector")
    mod.KaspaUtxoItem = _StubUtxoItem  # type: ignore[attr-defined]
    mod.diff_address_utxo_snapshot = diff_fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "app.kaspa_l1_inspector", mod)


def _simple_diff(
    prev_snapshot: dict[str, Any],
    current_utxos: list[dict[str, Any]],
    virtual_daa_score: int,
    *,
    min_confirmations: int = 10,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    next_snap: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    for entry in current_utxos:
        tx_id = str(entry["tx_id"])
        idx = int(entry.get("output_index", entry.get("index", 0)))
        key = f"{tx_id}:{idx}"
        block_daa = int(entry.get("block_daa_score", 0))
        confs = max(virtual_daa_score - block_daa, 0)
        confirmed = confs >= min_confirmations
        next_snap[key] = {
            "amount_sompi": int(entry.get("amount_sompi", entry.get("amount", 0))),
            "confirmed": confirmed,
        }
        if key not in prev_snapshot:
            events.append(
                {
                    "event_id": f"utxo.incoming:{key}",
                    "event_type": "utxo.incoming",
                    "tx_id": tx_id,
                    "output_index": idx,
                    "amount_sompi": int(entry.get("amount", 0)),
                    "confirmations": confs,
                }
            )
        elif confirmed and not prev_snapshot[key].get("confirmed", False):
            events.append(
                {
                    "event_id": f"utxo.confirmed:{key}",
                    "event_type": "utxo.confirmed",
                    "tx_id": tx_id,
                    "output_index": idx,
                    "amount_sompi": int(entry.get("amount", 0)),
                    "confirmations": confs,
                }
            )
    for key, old in prev_snapshot.items():
        if key not in next_snap:
            tx_id, idx_s = key.split(":", 1)
            events.append(
                {
                    "event_id": f"utxo.outgoing:{key}",
                    "event_type": "utxo.outgoing",
                    "tx_id": tx_id,
                    "output_index": int(idx_s),
                    "amount_sompi": int(old.get("amount_sompi", 0)),
                }
            )
    return next_snap, events


# ---------------------------------------------------------------- migration 0037


async def test_migration_0037_upgrade_and_downgrade_postgres(pg_server: PgServer) -> None:
    db_name = "kasgate_mig_0037_test"
    db_url = pg_server.make_url(db_name)
    pg_server.create_database(db_name)
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.upgrade, cfg, "0036_merchant_showcase")
    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert "l1_webhook_subscriptions" not in tables
        assert "l1_webhook_deliveries" not in tables

        await asyncio.to_thread(command.upgrade, cfg, "0037_l1_webhooks")
        async with engine.connect() as conn:
            sub_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("l1_webhook_subscriptions")}
            )
            deliv_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("l1_webhook_deliveries")}
            )
            sub_idx = await conn.run_sync(
                lambda c: {i["name"]: i["column_names"] for i in inspect(c).get_indexes("l1_webhook_subscriptions")}
            )
            deliv_uqs = await conn.run_sync(lambda c: inspect(c).get_unique_constraints("l1_webhook_deliveries"))
        assert sub_cols >= {
            "id",
            "merchant_id",
            "address",
            "target_url",
            "secret_ciphertext",
            "events",
            "min_confirmations",
            "status",
            "last_utxo_snapshot",
            "last_polled_at",
            "consecutive_failures",
            "billing_mode",
            "paid_until",
            "deliveries_used",
            "deliveries_quota",
            "created_at",
            "updated_at",
        }
        assert deliv_cols >= {
            "id",
            "subscription_id",
            "event_id",
            "event_type",
            "payload_json",
            "status",
            "attempts",
            "next_attempt_at",
            "last_http_status",
            "last_error",
            "delivered_at",
            "created_at",
            "updated_at",
        }
        assert sub_idx["ix_l1_webhook_subscriptions_status_paid_until"] == ["status", "paid_until"]
        assert sub_idx["ix_l1_webhook_subscriptions_merchant_status"] == ["merchant_id", "status"]
        assert any(set(u["column_names"]) == {"subscription_id", "event_id"} for u in deliv_uqs)

        await asyncio.to_thread(command.downgrade, cfg, "0036_merchant_showcase")
        async with engine.connect() as conn:
            tables_after = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert "l1_webhook_subscriptions" not in tables_after
        assert "l1_webhook_deliveries" not in tables_after
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- billing: 402 & replay


async def test_create_subscription_402_challenge_payment_and_replay(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_engine: StubEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_inspector(monkeypatch, _simple_diff)
    _mid, key = await _make_merchant(sessionmaker)

    payload = {
        "address": TN10_ADDR,
        "target_url": "https://hooks.example.com/kaspa",
        "events": ["utxo.incoming", "utxo.confirmed"],
        "min_confirmations": 10,
    }

    # Unpaid -> 402 with PAYMENT-REQUIRED for 100,000,000 sompi
    unpaid = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key))
    assert unpaid.status_code == 402
    assert unpaid.json()["code"] == "payment_required"
    req_hdr = unpaid.headers[HEADER_PAYMENT_REQUIRED]
    required = PaymentRequired.from_header(req_hdr)
    assert required.amount == "100000000"
    assert required.network == "kaspa:testnet-10"

    # Pay with valid PAYMENT-SIGNATURE -> 201 and secret shown once
    tx_id = uuid.uuid4().hex + uuid.uuid4().hex
    sig_hdr = make_signature_header(tx_id, required.nonce)
    created = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: sig_hdr},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["signing_secret"].startswith("whsec_")
    sub = body["subscription"]
    assert sub["address"] == TN10_ADDR
    assert sub["billing_mode"] == "402"
    assert sub["deliveries_quota"] == 1000
    assert "secret_ciphertext" not in sub
    assert "signing_secret" not in sub

    # Replaying the exact same tx/nonce -> 409 payment_replayed
    replayed = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: sig_hdr},
    )
    assert replayed.status_code == 409
    assert replayed.json()["code"] == "payment_replayed"

    # GET never returns signing_secret or secret_ciphertext
    listing = await client.get("/api/l1-webhooks/subscriptions", headers=bearer(key))
    assert listing.status_code == 200
    data = listing.json()
    assert len(data["subscriptions"]) == 1
    assert "signing_secret" not in data["subscriptions"][0]
    assert "secret_ciphertext" not in data["subscriptions"][0]
    assert data["limits"]["create_fee_sompi"] == 100_000_000
    assert data["limits"]["max_active"] == 10


# ---------------------------------------------------------------- billing: prepaid


async def test_create_subscription_prepaid_debit_and_insufficient_balance(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_inspector(monkeypatch, _simple_diff)
    mid, key = await _make_merchant(sessionmaker)

    payload = {
        "address": TN10_ADDR,
        "target_url": "https://hooks.example.com/prepaid",
        "events": ["utxo.incoming"],
        "billing_mode": "prepaid",
    }

    # No balance yet -> 402 insufficient_balance
    no_bal = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: PAYER_TN10_ADDR},
    )
    assert no_bal.status_code == 402
    assert no_bal.json()["code"] == "insufficient_balance"

    # Fund 150,000,000 sompi (1.5 KAS) -> first succeeds, second fails with insufficient_balance
    await _fund_prepaid(sessionmaker, mid, 150_000_000)

    ok = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: PAYER_TN10_ADDR},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["subscription"]["billing_mode"] == "prepaid"

    async with sessionmaker() as session:
        bal = (await session.execute(select(PrepaidBalance).where(PrepaidBalance.merchant_id == mid))).scalar_one()
        assert bal.balance_sompi == 50_000_000
        assert bal.debited_sompi == 100_000_000

    second = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: PAYER_TN10_ADDR},
    )
    assert second.status_code == 402
    assert second.json()["code"] == "insufficient_balance"


# ---------------------------------------------------------------- validation, SSRF, ownership, caps, rate limit


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://hooks.example.com/hook",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/hook",
        "https://100.64.0.1/hook",
        "https://localhost/hook",
        "https://user:pass@hooks.example.com/hook",
    ],
)
async def test_ssrf_urls_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    bad_url: str,
) -> None:
    _mid, key = await _make_merchant(sessionmaker)
    res = await client.post(
        "/api/l1-webhooks/subscriptions",
        json={
            "address": TN10_ADDR,
            "target_url": bad_url,
            "events": ["utxo.incoming"],
        },
        headers=bearer(key),
    )
    assert res.status_code == 422


async def test_network_mismatch_address_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    _mid, key = await _make_merchant(sessionmaker)
    res = await client.post(
        "/api/l1-webhooks/subscriptions",
        json={
            "address": MAINNET_ADDR,
            "target_url": "https://hooks.example.com/hook",
            "events": ["utxo.incoming"],
        },
        headers=bearer(key),
    )
    assert res.status_code == 422
    assert "kaspatest:" in res.json()["detail"]


async def test_ownership_isolation_crud_cap_and_rate_limit(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_inspector(monkeypatch, _simple_diff)
    override_settings(l1_webhook_max_active_per_merchant=2, rl_l1_webhook_write_per_minute=20)
    mid_a, key_a = await _make_merchant(sessionmaker)
    _mid_b, key_b = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid_a, 500_000_000)

    payload = {
        "address": TN10_ADDR,
        "target_url": "https://hooks.example.com/a",
        "events": ["utxo.incoming"],
        "billing_mode": "prepaid",
    }
    r1 = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key_a))
    assert r1.status_code == 201
    sub_id = r1.json()["subscription"]["id"]

    # Merchant B cannot PATCH, DELETE, list deliveries, or test Merchant A's subscription
    assert (
        await client.patch(f"/api/l1-webhooks/subscriptions/{sub_id}", json={"status": "paused"}, headers=bearer(key_b))
    ).status_code == 404
    assert (await client.delete(f"/api/l1-webhooks/subscriptions/{sub_id}", headers=bearer(key_b))).status_code == 404
    assert (
        await client.get(f"/api/l1-webhooks/subscriptions/{sub_id}/deliveries", headers=bearer(key_b))
    ).status_code == 404
    assert (
        await client.post(f"/api/l1-webhooks/subscriptions/{sub_id}/test", headers=bearer(key_b))
    ).status_code == 404

    # Merchant A can PATCH target_url, events, min_confirmations, status
    patched = await client.patch(
        f"/api/l1-webhooks/subscriptions/{sub_id}",
        json={"status": "paused", "min_confirmations": 20, "events": ["utxo.incoming", "utxo.outgoing"]},
        headers=bearer(key_a),
    )
    assert patched.status_code == 200
    assert patched.json()["status"] == "paused"
    assert patched.json()["min_confirmations"] == 20

    # Extra forbidden billing fields are rejected
    tamper = await client.patch(
        f"/api/l1-webhooks/subscriptions/{sub_id}",
        json={"deliveries_quota": 999999},
        headers=bearer(key_a),
    )
    assert tamper.status_code == 422

    # Resume -> active, create 2nd -> ok, 3rd -> hits max_active=2 cap
    assert (
        await client.patch(f"/api/l1-webhooks/subscriptions/{sub_id}", json={"status": "active"}, headers=bearer(key_a))
    ).status_code == 200
    assert (await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key_a))).status_code == 201
    r3 = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key_a))
    assert r3.status_code == 422

    # Delete works
    assert (await client.delete(f"/api/l1-webhooks/subscriptions/{sub_id}", headers=bearer(key_a))).status_code == 204
    assert (await client.delete(f"/api/l1-webhooks/subscriptions/{sub_id}", headers=bearer(key_a))).status_code == 404

    # Rate limit check
    override_settings(rl_l1_webhook_write_per_minute=1)
    mid_c, key_c = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid_c, 300_000_000)
    assert (await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key_c))).status_code == 201
    assert (await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key_c))).status_code == 429


# ---------------------------------------------------------------- snapshot seeding, watcher, HMAC, retries, test


async def test_snapshot_seeding_watcher_dedup_hmac_and_test_endpoint(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_engine: StubEngine,
    webhook_receiver: WebhookReceiver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_inspector(monkeypatch, _simple_diff)
    mid, key = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid, 200_000_000)

    utxo_state: list[dict[str, Any]] = [
        {"address": TN10_ADDR, "tx_id": "a" * 64, "index": 0, "amount": 50_000_000, "block_daa_score": 100}
    ]

    async def _utxos_for_addresses(addresses: list[str]) -> list[dict[str, Any]]:
        return [u for u in utxo_state if u["address"] in addresses]

    monkeypatch.setattr(stub_engine, "utxos_for_addresses", _utxos_for_addresses, raising=False)
    stub_engine.virtual_daa_score_value = 120

    # Create subscription -> seeds existing UTXO into last_utxo_snapshot
    res = await client.post(
        "/api/l1-webhooks/subscriptions",
        json={
            "address": TN10_ADDR,
            "target_url": "https://hooks.example.com/live",
            "events": ["utxo.incoming", "utxo.confirmed"],
            "min_confirmations": 10,
            "billing_mode": "prepaid",
        },
        headers=bearer(key),
    )
    assert res.status_code == 201
    sub_id = uuid.UUID(res.json()["subscription"]["id"])
    secret = res.json()["signing_secret"]

    settings = get_settings()
    # First poll with unchanged UTXOs -> 0 new events!
    assert await poll_l1_subscriptions_once(sessionmaker, stub_engine, settings) == 0

    # New incoming UTXO arrives -> 1 event enqueued
    utxo_state.append(
        {"address": TN10_ADDR, "tx_id": "b" * 64, "index": 1, "amount": 75_000_000, "block_daa_score": 118}
    )
    assert await poll_l1_subscriptions_once(sessionmaker, stub_engine, settings) == 1

    # Polling again with same UTXO does not duplicate
    assert await poll_l1_subscriptions_once(sessionmaker, stub_engine, settings) == 0

    # Deliver via watcher client -> verify HMAC signature & headers
    wh_client = httpx.AsyncClient(transport=httpx.MockTransport(webhook_receiver))
    try:
        assert await deliver_due_l1_webhooks(sessionmaker, wh_client, settings, jitter=0.5) == 1
    finally:
        await wh_client.aclose()

    assert len(webhook_receiver.requests) == 1
    req = webhook_receiver.requests[0]
    assert req.headers[L1_EVENT_HEADER] == "utxo.incoming"
    assert req.headers[WEBHOOK_NETWORK_HEADER] == "kaspa:testnet-10"
    assert req.headers[WEBHOOK_DELIVERY_ID_HEADER]
    assert verify_signature(
        secret,
        req.headers[WEBHOOK_SIGNATURE_HEADER],
        req.content,
        expected_network="kaspa:testnet-10",
        network_header=req.headers[WEBHOOK_NETWORK_HEADER],
    )

    # Test synthetic /test endpoint
    test_res = await client.post(f"/api/l1-webhooks/subscriptions/{sub_id}/test", headers=bearer(key))
    assert test_res.status_code == 200
    assert test_res.json()["delivery"]["event_type"] == "l1.webhook.test"
    assert test_res.json()["delivery"]["status"] == "delivered"

    # List deliveries shows both events
    delivs = await client.get(f"/api/l1-webhooks/subscriptions/{sub_id}/deliveries?limit=25", headers=bearer(key))
    assert delivs.status_code == 200
    assert len(delivs.json()["deliveries"]) == 2


async def test_retries_dead_letter_auto_disable_and_hourly_cap(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_engine: StubEngine,
    webhook_receiver: WebhookReceiver,
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_inspector(monkeypatch, _simple_diff)
    override_settings(
        l1_webhook_max_attempts=2,
        l1_webhook_disable_after_failures=2,
        l1_webhook_hourly_delivery_cap=2,
        webhook_backoff_base_seconds=1.0,
    )
    mid, key = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid, 200_000_000)

    utxo_state: list[dict[str, Any]] = []

    async def _utxos_for_addresses(addresses: list[str]) -> list[dict[str, Any]]:
        return [u for u in utxo_state if u["address"] in addresses]

    monkeypatch.setattr(stub_engine, "utxos_for_addresses", _utxos_for_addresses, raising=False)
    stub_engine.virtual_daa_score_value = 200

    res = await client.post(
        "/api/l1-webhooks/subscriptions",
        json={
            "address": TN10_ADDR,
            "target_url": "https://hooks.example.com/flaky",
            "events": ["utxo.incoming"],
            "billing_mode": "prepaid",
        },
        headers=bearer(key),
    )
    assert res.status_code == 201
    sub_id = uuid.UUID(res.json()["subscription"]["id"])

    # Add 3 incoming UTXOs; hourly cap is 2 so only 2 deliveries are enqueued
    for idx in range(3):
        utxo_state.append(
            {"address": TN10_ADDR, "tx_id": f"{idx}" * 64, "index": idx, "amount": 10_000, "block_daa_score": 190}
        )
    settings = get_settings()
    base_time = datetime.now(UTC)
    assert await poll_l1_subscriptions_once(sessionmaker, stub_engine, settings, now=base_time) == 2

    # Receiver returns 500 -> attempt 1 backs off, attempt 2 marks dead and disables subscription
    webhook_receiver.status = 500
    wh_client = httpx.AsyncClient(transport=httpx.MockTransport(webhook_receiver))
    try:
        assert await deliver_due_l1_webhooks(sessionmaker, wh_client, settings, now=base_time, jitter=0.5) == 2
        # Advance time past backoff so both retry and hit max_attempts=2 -> dead -> auto-disabled
        later = base_time + timedelta(seconds=10)
        assert await deliver_due_l1_webhooks(sessionmaker, wh_client, settings, now=later, jitter=0.5) == 2
    finally:
        await wh_client.aclose()

    async with sessionmaker() as session:
        sub = (
            await session.execute(select(L1WebhookSubscription).where(L1WebhookSubscription.id == sub_id))
        ).scalar_one()
        assert sub.status == "disabled"
        assert sub.consecutive_failures == 2
        rows = (
            (await session.execute(select(L1WebhookDelivery).where(L1WebhookDelivery.subscription_id == sub_id)))
            .scalars()
            .all()
        )
        assert all(row.status == "dead" for row in rows)
