"""Real-time Kaspa L1 webhooks tests: migration 0037, CRUD, SSRF, billing (402 + prepaid), watcher, HMAC, retries."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from alembic import command
from kaspa import NetworkType, PrivateKey, sign_message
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
    PaymentSignature,
    PrepaidDebitHeader,
    prepaid_body_hash,
)
from app.security import generate_api_key, hash_api_key
from app.webhooks import verify_signature
from tests.conftest import (
    OTHER_KEY,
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


def _rpc_utxo(tx_char: str, index: int, amount: int, block_daa: int) -> dict[str, Any]:
    """One node UTXO entry in RPC form for `address`."""
    return {
        "address": TN10_ADDR,
        "outpoint": {"transactionId": tx_char * 64, "index": index},
        "utxoEntry": {
            "amount": amount,
            "blockDaaScore": block_daa,
            "isCoinbase": False,
            "scriptPublicKey": {"version": 0, "scriptPublicKey": "20" + "11" * 32 + "ac"},
        },
    }


def _install_node(
    stub_engine: StubEngine, monkeypatch: pytest.MonkeyPatch, state: list[dict[str, Any]], daa: int
) -> None:
    async def _utxos_for_address(address: str) -> list[dict[str, Any]]:
        return [dict(u) for u in state if u["address"] == address]

    async def _block_dag_info() -> dict[str, Any]:
        return {"virtualDaaScore": daa}

    monkeypatch.setattr(stub_engine, "utxos_for_address", _utxos_for_address, raising=False)
    monkeypatch.setattr(stub_engine, "block_dag_info", _block_dag_info, raising=False)


# ---------------------------------------------------------------- signed prepaid helpers


def _prepaid_payload(target: str = "https://hooks.example.com/prepaid") -> dict[str, Any]:
    return {
        "address": TN10_ADDR,
        "target_url": target,
        "events": ["utxo.incoming"],
        "billing_mode": "prepaid",
    }


async def _signed_prepaid_headers(
    client: httpx.AsyncClient,
    key: str,
    body: bytes,
    *,
    sign_key: PrivateKey = PAYER_KEY,
    payer: str = PAYER_TN10_ADDR,
) -> dict[str, str]:
    """Request an L1 prepaid challenge for the exact body bytes and sign it with the depositing key."""
    issued = await client.post(
        "/api/l1-webhooks/subscriptions/prepaid-challenge",
        json={"payer_address": payer, "body_hash": prepaid_body_hash(body)},
        headers=bearer(key),
    )
    assert issued.status_code == 201, issued.text
    challenge = issued.json()
    header = PrepaidDebitHeader(nonce=challenge["nonce"], signature=sign_message(challenge["message"], sign_key))
    return {**bearer(key), HEADER_PREPAID_DEBIT: header.to_header()}


async def _post_prepaid(client: httpx.AsyncClient, key: str, payload: dict[str, Any], **kwargs: Any) -> httpx.Response:
    body = json.dumps(payload).encode()
    headers = await _signed_prepaid_headers(client, key, body, **kwargs)
    return await client.post(
        "/api/l1-webhooks/subscriptions",
        content=body,
        headers={**headers, "Content-Type": "application/json"},
    )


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
    mid, key = await _make_merchant(sessionmaker)
    payload = _prepaid_payload()

    # Unsigned billing_mode prepaid is refused and never debits.
    no_header = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key))
    assert no_header.status_code == 402
    assert no_header.json()["code"] == "prepaid_signature_required"

    # A plain Kaspa address is not a signed debit header.
    plain = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: PAYER_TN10_ADDR},
    )
    assert plain.status_code == 400

    # No balance yet: the challenge itself reports insufficient balance.
    body = json.dumps(payload).encode()
    no_bal = await client.post(
        "/api/l1-webhooks/subscriptions/prepaid-challenge",
        json={"payer_address": PAYER_TN10_ADDR, "body_hash": prepaid_body_hash(body)},
        headers=bearer(key),
    )
    assert no_bal.status_code == 402

    # Fund 150,000,000 sompi (1.5 KAS): first signed debit succeeds, second fails with insufficient_balance.
    await _fund_prepaid(sessionmaker, mid, 150_000_000)
    ok = await _post_prepaid(client, key, payload)
    assert ok.status_code == 201, ok.text
    assert ok.json()["subscription"]["billing_mode"] == "prepaid"

    async with sessionmaker() as session:
        bal = (await session.execute(select(PrepaidBalance).where(PrepaidBalance.merchant_id == mid))).scalar_one()
        assert bal.balance_sompi == 50_000_000
        assert bal.debited_sompi == 100_000_000

    second = await client.post(
        "/api/l1-webhooks/subscriptions/prepaid-challenge",
        json={"payer_address": PAYER_TN10_ADDR, "body_hash": prepaid_body_hash(body)},
        headers=bearer(key),
    )
    assert second.status_code == 402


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
    r1 = await _post_prepaid(client, key_a, payload)
    assert r1.status_code == 201, r1.text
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
    assert (await _post_prepaid(client, key_a, payload)).status_code == 201
    r3 = await _post_prepaid(client, key_a, payload)
    assert r3.status_code == 422

    # Delete works
    assert (await client.delete(f"/api/l1-webhooks/subscriptions/{sub_id}", headers=bearer(key_a))).status_code == 204
    assert (await client.delete(f"/api/l1-webhooks/subscriptions/{sub_id}", headers=bearer(key_a))).status_code == 404

    # Rate limit check
    override_settings(rl_l1_webhook_write_per_minute=1)
    mid_c, key_c = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid_c, 300_000_000)
    unpaid = await client.post(
        "/api/l1-webhooks/subscriptions",
        json={"address": TN10_ADDR, "target_url": "https://hooks.example.com/c", "events": ["utxo.incoming"]},
        headers=bearer(key_c),
    )
    assert unpaid.status_code == 402
    assert (await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key_c))).status_code == 429


# ---------------------------------------------------------------- snapshot seeding, watcher, HMAC, retries, test


async def test_snapshot_seeding_watcher_dedup_hmac_and_test_endpoint(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_engine: StubEngine,
    webhook_receiver: WebhookReceiver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, key = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid, 200_000_000)

    utxo_state: list[dict[str, Any]] = [_rpc_utxo("a", 0, 50_000_000, 100)]
    _install_node(stub_engine, monkeypatch, utxo_state, 120)

    # Create subscription -> seeds existing UTXO into last_utxo_snapshot
    res = await _post_prepaid(
        client,
        key,
        {
            "address": TN10_ADDR,
            "target_url": "https://hooks.example.com/live",
            "events": ["utxo.incoming", "utxo.confirmed"],
            "min_confirmations": 10,
            "billing_mode": "prepaid",
        },
    )
    assert res.status_code == 201
    sub_id = uuid.UUID(res.json()["subscription"]["id"])
    secret = res.json()["signing_secret"]

    settings = get_settings()
    # First poll with unchanged UTXOs -> 0 new events!
    assert await poll_l1_subscriptions_once(sessionmaker, stub_engine, settings) == 0

    # New incoming UTXO arrives -> 1 event enqueued
    utxo_state.append(_rpc_utxo("b", 1, 75_000_000, 118))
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
    override_settings(
        l1_webhook_max_attempts=2,
        l1_webhook_disable_after_failures=2,
        l1_webhook_hourly_delivery_cap=2,
        webhook_backoff_base_seconds=1.0,
    )
    mid, key = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid, 200_000_000)

    utxo_state: list[dict[str, Any]] = []
    _install_node(stub_engine, monkeypatch, utxo_state, 200)

    res = await _post_prepaid(
        client,
        key,
        {
            "address": TN10_ADDR,
            "target_url": "https://hooks.example.com/flaky",
            "events": ["utxo.incoming"],
            "billing_mode": "prepaid",
        },
    )
    assert res.status_code == 201
    sub_id = uuid.UUID(res.json()["subscription"]["id"])

    # Add 3 incoming UTXOs; hourly cap is 2 so only 2 deliveries are enqueued
    for idx in range(3):
        utxo_state.append(_rpc_utxo(str(idx + 1), idx, 10_000, 190))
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


# ---------------------------------------------------------------- QA round 1 regressions


async def _issue_challenge_json(client: httpx.AsyncClient, key: str, body: bytes) -> dict[str, Any]:
    issued = await client.post(
        "/api/l1-webhooks/subscriptions/prepaid-challenge",
        json={"payer_address": PAYER_TN10_ADDR, "body_hash": prepaid_body_hash(body)},
        headers=bearer(key),
    )
    assert issued.status_code == 201, issued.text
    data: dict[str, Any] = issued.json()
    return data


def _sign_challenge(challenge: dict[str, Any], sign_key: PrivateKey = PAYER_KEY) -> str:
    return PrepaidDebitHeader(
        nonce=challenge["nonce"], signature=sign_message(challenge["message"], sign_key)
    ).to_header()


async def _balances(maker: async_sessionmaker[AsyncSession]) -> list[tuple[int, int]]:
    async with maker() as session:
        rows = (await session.execute(select(PrepaidBalance))).scalars().all()
        return sorted((r.balance_sompi, r.debited_sompi) for r in rows)


async def _subscription_count(maker: async_sessionmaker[AsyncSession]) -> int:
    async with maker() as session:
        return len((await session.execute(select(L1WebhookSubscription.id))).scalars().all())


async def test_prepaid_challenge_is_bound_to_route_body_merchant_and_expiry(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: Any,
) -> None:
    override_settings(rl_l1_webhook_write_per_minute=200)
    from app.proxy import prepaid_challenge_key

    mid, key = await _make_merchant(sessionmaker)
    other_mid, _other_key = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid, 1_000_000_000)
    payload = _prepaid_payload("https://hooks.example.com/bound")
    body = json.dumps(payload).encode()

    issued = await _issue_challenge_json(client, key, body)
    assert issued["slug"] == "__l1_webhooks__"
    assert issued["method"] == "POST"
    assert issued["path"] == "/api/l1-webhooks/subscriptions"
    assert issued["body_hash"] == prepaid_body_hash(body)
    assert issued["merchant_id"] == str(mid)
    assert issued["amount_sompi"] == "100000000"

    async def attempt(
        mutate: dict[str, Any] | None = None,
        *,
        content: bytes = body,
        sign_key: PrivateKey = PAYER_KEY,
        query: str = "",
    ) -> httpx.Response:
        challenge = await _issue_challenge_json(client, key, body)
        if mutate:
            raw = json.loads(await redis.get(prepaid_challenge_key(challenge["nonce"])))
            raw.update(mutate)
            await redis.set(prepaid_challenge_key(challenge["nonce"]), json.dumps(raw))
        return await client.post(
            f"/api/l1-webhooks/subscriptions{query}",
            content=content,
            headers={
                **bearer(key),
                HEADER_PREPAID_DEBIT: _sign_challenge(challenge, sign_key),
                "Content-Type": "application/json",
            },
        )

    before = await _balances(sessionmaker)
    cases = [
        await attempt({"merchantId": str(other_mid)}),
        await attempt({"slug": "cheap"}),
        await attempt({"method": "GET"}),
        await attempt({"path": "/p/cheap"}),
        await attempt({"bodyHash": "0" * 64}),
        await attempt(content=json.dumps({**payload, "min_confirmations": 11}).encode()),
        await attempt(query="?x=1"),
        await attempt({"expiresAt": (datetime.now(UTC) - timedelta(seconds=5)).isoformat()}),
        await attempt(sign_key=OTHER_KEY),
    ]
    for res in cases:
        assert res.status_code == 402, res.text
    assert await _balances(sessionmaker) == before
    assert await _subscription_count(sessionmaker) == 0

    for bad in ("not base64!", "!!!!", PAYER_TN10_ADDR, "eyJub25jZSI6ICJ4In0="):
        res = await client.post(
            "/api/l1-webhooks/subscriptions",
            content=body,
            headers={**bearer(key), HEADER_PREPAID_DEBIT: bad, "Content-Type": "application/json"},
        )
        assert res.status_code in (400, 402), (bad, res.status_code, res.text)
    assert await _balances(sessionmaker) == before

    ok = await attempt()
    assert ok.status_code == 201, ok.text


async def test_platform_merchant_scope_blocks_other_merchants_challenges(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: Any,
) -> None:
    from app.proxy import prepaid_challenge_key

    platform_mid, _ = await _make_merchant(sessionmaker)
    mid, key = await _make_merchant(sessionmaker)
    override_settings(upstream_admin_merchant_ids=json.dumps([str(platform_mid)]))
    await _fund_prepaid(sessionmaker, platform_mid, 500_000_000)
    await _fund_prepaid(sessionmaker, mid, 500_000_000)
    payload = _prepaid_payload("https://hooks.example.com/platform")
    body = json.dumps(payload).encode()

    challenge = await _issue_challenge_json(client, key, body)
    assert challenge["merchant_id"] == str(platform_mid)
    raw = json.loads(await redis.get(prepaid_challenge_key(challenge["nonce"])))
    raw["merchantId"] = str(mid)
    await redis.set(prepaid_challenge_key(challenge["nonce"]), json.dumps(raw))
    hijack = await client.post(
        "/api/l1-webhooks/subscriptions",
        content=body,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: _sign_challenge(challenge), "Content-Type": "application/json"},
    )
    assert hijack.status_code == 402, hijack.text

    ok = await _post_prepaid(client, key, payload)
    assert ok.status_code == 201, ok.text
    async with sessionmaker() as session:
        platform_bal = (
            await session.execute(select(PrepaidBalance).where(PrepaidBalance.merchant_id == platform_mid))
        ).scalar_one()
        own_bal = (await session.execute(select(PrepaidBalance).where(PrepaidBalance.merchant_id == mid))).scalar_one()
    assert platform_bal.balance_sompi == 400_000_000
    assert own_bal.balance_sompi == 500_000_000


async def test_unsigned_prepaid_never_debits_and_signed_debit_writes_ledger(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    from app.models import PrepaidLedgerEntry
    from app.proxy import prepaid_challenge_key

    mid, key = await _make_merchant(sessionmaker)
    await _fund_prepaid(sessionmaker, mid, 500_000_000)
    payload = _prepaid_payload("https://hooks.example.com/ledger")
    body = json.dumps(payload).encode()
    before = await _balances(sessionmaker)

    for headers in (
        bearer(key),
        {**bearer(key), HEADER_PREPAID_DEBIT: PAYER_TN10_ADDR},
        {**bearer(key), HEADER_PREPAID_DEBIT: payer_public_key(PAYER_TN10_ADDR) or ""},
    ):
        res = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=headers)
        assert res.status_code in (400, 402), res.text
    assert await _balances(sessionmaker) == before

    challenge = await _issue_challenge_json(client, key, body)
    signed = _sign_challenge(challenge)
    ok = await client.post(
        "/api/l1-webhooks/subscriptions",
        content=body,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: signed, "Content-Type": "application/json"},
    )
    assert ok.status_code == 201, ok.text
    sub_id = ok.json()["subscription"]["id"]
    async with sessionmaker() as session:
        bal = (await session.execute(select(PrepaidBalance).where(PrepaidBalance.merchant_id == mid))).scalar_one()
        ledger = (await session.execute(select(PrepaidLedgerEntry))).scalars().all()
        sub = await session.get(L1WebhookSubscription, uuid.UUID(sub_id))
    assert bal.balance_sompi == 400_000_000
    assert len(ledger) == 1
    assert ledger[0].kind == "l1_webhook_debit"
    assert ledger[0].direction == "debit"
    assert ledger[0].amount_sompi == 100_000_000
    assert ledger[0].balance_after_sompi == 400_000_000
    assert ledger[0].balance_id == bal.id
    assert sub is not None and sub.payment_nonce == challenge["nonce"]
    assert await redis.get(prepaid_challenge_key(challenge["nonce"])) is None

    await redis.flushall()
    replay = await client.post(
        "/api/l1-webhooks/subscriptions",
        content=body,
        headers={**bearer(key), HEADER_PREPAID_DEBIT: signed, "Content-Type": "application/json"},
    )
    assert replay.status_code in (402, 409), replay.text
    assert (await _balances(sessionmaker)) == [(400_000_000, 100_000_000)]


async def _pay_402(client: httpx.AsyncClient, key: str, payload: dict[str, Any]) -> tuple[httpx.Response, str, str]:
    unpaid = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key))
    assert unpaid.status_code == 402, unpaid.text
    required = PaymentRequired.from_header(unpaid.headers[HEADER_PAYMENT_REQUIRED])
    tx_id = uuid.uuid4().hex + uuid.uuid4().hex
    sig = make_signature_header(tx_id, required.nonce)
    res = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: sig},
    )
    return res, tx_id, sig


async def test_402_replay_is_durable_in_postgres_after_redis_flush(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    _mid, key = await _make_merchant(sessionmaker)
    payload = {"address": TN10_ADDR, "target_url": "https://hooks.example.com/durable", "events": ["utxo.incoming"]}
    created, tx_id, sig = await _pay_402(client, key, payload)
    assert created.status_code == 201, created.text
    async with sessionmaker() as session:
        sub = (await session.execute(select(L1WebhookSubscription))).scalar_one()
        nonce = PaymentSignature.from_header(sig).nonce
    assert sub.payment_tx_id == tx_id
    assert sub.payment_nonce == nonce

    await redis.flushall()
    replay = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: sig},
    )
    assert replay.status_code == 409, replay.text
    assert replay.json()["code"] == "payment_replayed"

    # Same tx id under a fresh challenge nonce is still a replay.
    await redis.flushall()
    unpaid = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key))
    fresh = PaymentRequired.from_header(unpaid.headers[HEADER_PAYMENT_REQUIRED])
    same_tx = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: make_signature_header(tx_id, fresh.nonce)},
    )
    assert same_tx.status_code == 409, same_tx.text

    # Same nonce with another tx id is a replay too.
    await redis.flushall()
    same_nonce = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={
            **bearer(key),
            HEADER_PAYMENT_SIGNATURE: make_signature_header(uuid.uuid4().hex + uuid.uuid4().hex, nonce),
        },
    )
    assert same_nonce.status_code == 409, same_nonce.text
    assert await _subscription_count(sessionmaker) == 1


async def test_402_verifies_before_claiming_and_shares_proxy_tx_namespace(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    stub_engine: StubEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    from app.payments import PaymentVerificationError
    from app.proxy import REPLAY_LOCK_PREFIX

    _mid, key = await _make_merchant(sessionmaker)
    payload = {"address": TN10_ADDR, "target_url": "https://hooks.example.com/shared", "events": ["utxo.incoming"]}

    # An invalid payment must not burn its tx id.
    unpaid = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key))
    required = PaymentRequired.from_header(unpaid.headers[HEADER_PAYMENT_REQUIRED])
    bad_tx = uuid.uuid4().hex + uuid.uuid4().hex
    monkeypatch.setattr(stub_engine, "verify_error", PaymentVerificationError("invalid_payment", "bad payment"))
    bad = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: make_signature_header(bad_tx, required.nonce)},
    )
    assert bad.status_code == 402, bad.text
    assert await redis.exists(f"{REPLAY_LOCK_PREFIX}{bad_tx}") == 0
    monkeypatch.setattr(stub_engine, "verify_error", None)

    # A tx already claimed by the proxy (/p/{slug}) cannot also buy a subscription.
    proxy_tx = uuid.uuid4().hex + uuid.uuid4().hex
    await redis.set(f"{REPLAY_LOCK_PREFIX}{proxy_tx}", "1")
    blocked = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={**bearer(key), HEADER_PAYMENT_SIGNATURE: make_signature_header(proxy_tx, required.nonce)},
    )
    assert blocked.status_code == 409, blocked.text

    # verified.tx_id differing from signature.txId is checked against the durable record.
    created, used_tx, _sig = await _pay_402(client, key, payload)
    assert created.status_code == 201, created.text
    unpaid2 = await client.post("/api/l1-webhooks/subscriptions", json=payload, headers=bearer(key))
    required2 = PaymentRequired.from_header(unpaid2.headers[HEADER_PAYMENT_REQUIRED])
    original_verified = stub_engine._verified

    def _other_tx(signature: Any, req: Any) -> Any:
        return dataclasses.replace(original_verified(signature, req), tx_id=used_tx)

    monkeypatch.setattr(stub_engine, "_verified", _other_tx)
    # Drop only the replay locks; the fresh challenge stays, so Postgres alone must refuse the replay.
    lock_keys = (
        await redis.keys("kasgate:tx:*")
        + await redis.keys("kasgate:l1wh:tx:*")
        + await redis.keys("kasgate:l1wh:nonce:*")
    )
    for k in lock_keys:
        await redis.delete(k)
    mismatch = await client.post(
        "/api/l1-webhooks/subscriptions",
        json=payload,
        headers={
            **bearer(key),
            HEADER_PAYMENT_SIGNATURE: make_signature_header(uuid.uuid4().hex + uuid.uuid4().hex, required2.nonce),
        },
    )
    assert mismatch.status_code == 409, mismatch.text
    assert await _subscription_count(sessionmaker) == 1


async def test_active_cap_locks_merchant_row_on_create_and_reactivation(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, key = await _make_merchant(sessionmaker)
    payload = {"address": TN10_ADDR, "target_url": "https://hooks.example.com/lock", "events": ["utxo.incoming"]}
    statements: list[str] = []
    original = AsyncSession.execute

    async def spy(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        statements.append(str(statement))
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", spy)
    created, _tx, _sig = await _pay_402(client, key, payload)
    assert created.status_code == 201, created.text
    lock_at = next(i for i, s in enumerate(statements) if "FOR UPDATE" in s and "merchants" in s)
    count_at = next(i for i, s in enumerate(statements) if "count(" in s and "l1_webhook_subscriptions" in s)
    assert lock_at < count_at

    sub_id = created.json()["subscription"]["id"]
    assert (
        await client.patch(f"/api/l1-webhooks/subscriptions/{sub_id}", json={"status": "paused"}, headers=bearer(key))
    ).status_code == 200
    statements.clear()
    resumed = await client.patch(
        f"/api/l1-webhooks/subscriptions/{sub_id}", json={"status": "active"}, headers=bearer(key)
    )
    assert resumed.status_code == 200, resumed.text
    lock_at = next(i for i, s in enumerate(statements) if "FOR UPDATE" in s and "merchants" in s)
    count_at = next(i for i, s in enumerate(statements) if "count(" in s and "l1_webhook_subscriptions" in s)
    assert lock_at < count_at
    assert mid is not None


async def test_active_cap_of_ten_is_enforced_on_create_and_reactivation(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: Any,
) -> None:
    override_settings(rl_l1_webhook_write_per_minute=200)
    _mid, key = await _make_merchant(sessionmaker)
    ids: list[str] = []
    for i in range(10):
        payload = {"address": TN10_ADDR, "target_url": f"https://hooks.example.com/cap{i}", "events": ["utxo.incoming"]}
        res, _tx, _sig = await _pay_402(client, key, payload)
        assert res.status_code == 201, res.text
        ids.append(res.json()["subscription"]["id"])
    payload = {"address": TN10_ADDR, "target_url": "https://hooks.example.com/cap10", "events": ["utxo.incoming"]}
    res, _tx, _sig = await _pay_402(client, key, payload)
    assert res.status_code == 422, res.text
    assert (
        await client.patch(f"/api/l1-webhooks/subscriptions/{ids[0]}", json={"status": "paused"}, headers=bearer(key))
    ).status_code == 200
    res, _tx, _sig = await _pay_402(client, key, payload)
    assert res.status_code == 201, res.text
    reactivate = await client.patch(
        f"/api/l1-webhooks/subscriptions/{ids[0]}", json={"status": "active"}, headers=bearer(key)
    )
    assert reactivate.status_code == 422, reactivate.text
