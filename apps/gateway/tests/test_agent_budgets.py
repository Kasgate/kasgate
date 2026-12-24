"""Scoped agent budget keys tests: migration 0038, CRUD, isolation, /p/{slug} caps, concurrency, and refunds."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from alembic import command
from kaspa import NetworkType
from sqlalchemy import inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.agent_budgets import hash_agent_budget_key
from app.kaspa_types import payer_public_key
from app.models import (
    LEDGER_KIND_AGENT_BUDGET_DEBIT,
    LEDGER_KIND_AGENT_BUDGET_REFUND,
    AgentBudgetKey,
    Merchant,
    PrepaidBalance,
    PrepaidLedgerEntry,
)
from app.schemas import HEADER_AGENT_BUDGET_KEY, HEADER_PREPAID_RECEIPT, PrepaidReceipt
from app.security import generate_api_key, hash_api_key
from tests.conftest import (
    OTHER_KEY,
    PAYER_KEY,
    PgServer,
    Upstream,
    alembic_config,
    bearer,
    seed_endpoint,
)

BUYER_A_ADDR = PAYER_KEY.to_address(NetworkType.Testnet).to_string()
BUYER_B_ADDR = OTHER_KEY.to_address(NetworkType.Testnet).to_string()


async def _make_account(
    maker: async_sessionmaker[AsyncSession],
    *,
    name: str = "Agent Buyer",
    kaspa_address: str | None = BUYER_A_ADDR,
) -> tuple[uuid.UUID, str]:
    api_key = generate_api_key()
    merchant = Merchant(
        display_name=name,
        api_key_hash=hash_api_key(api_key),
        kaspa_address=kaspa_address,
        email=f"{uuid.uuid4().hex}@example.com",
        email_verified_at=datetime.now(UTC),
    )
    async with maker() as session:
        session.add(merchant)
        await session.commit()
        return merchant.id, api_key


async def _fund_prepaid(
    maker: async_sessionmaker[AsyncSession],
    seller_merchant_id: uuid.UUID,
    payer_address: str,
    amount_sompi: int,
    *,
    refund_hold_sompi: int = 0,
    expires_at: datetime | None = None,
) -> PrepaidBalance:
    pubkey = payer_public_key(payer_address)
    assert pubkey is not None
    bal = PrepaidBalance(
        merchant_id=seller_merchant_id,
        payer_address=payer_address,
        payer_public_key=pubkey,
        balance_sompi=amount_sompi,
        deposited_sompi=amount_sompi,
        debited_sompi=0,
        refunded_sompi=0,
        expired_sompi=0,
        refund_hold_sompi=refund_hold_sompi,
        credited_sompi=0,
        credit_balance_sompi=0,
        expires_at=expires_at or (datetime.now(UTC) + timedelta(days=30)),
    )
    async with maker() as session:
        session.add(bal)
        await session.commit()
        await session.refresh(bal)
        return bal


# ---------------------------------------------------------------- migration 0038


async def test_migration_0038_upgrade_and_downgrade_postgres(pg_server: PgServer) -> None:
    db_name = "kasgate_mig_0038_test"
    db_url = pg_server.make_url(db_name)
    pg_server.create_database(db_name)
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.upgrade, cfg, "0037_l1_webhooks")
    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert "agent_budget_keys" not in tables

        await asyncio.to_thread(command.upgrade, cfg, "0038_agent_budget_keys")
        async with engine.connect() as conn:
            cols = await conn.run_sync(lambda c: {col["name"] for col in inspect(c).get_columns("agent_budget_keys")})
            indexes = await conn.run_sync(
                lambda c: {i["name"]: i["column_names"] for i in inspect(c).get_indexes("agent_budget_keys")}
            )
        assert cols >= {
            "id",
            "merchant_id",
            "key_prefix",
            "key_hash",
            "label",
            "max_per_call_sompi",
            "daily_limit_sompi",
            "total_limit_sompi",
            "spent_today_sompi",
            "spent_today_date",
            "spent_total_sompi",
            "allowed_endpoint_slugs",
            "expires_at",
            "status",
            "created_at",
            "last_used_at",
            "revoked_at",
        }
        assert indexes["ix_agent_budget_keys_key_hash"] == ["key_hash"]
        assert indexes["ix_agent_budget_keys_merchant_id_status"] == ["merchant_id", "status"]

        await asyncio.to_thread(command.downgrade, cfg, "0037_l1_webhooks")
        async with engine.connect() as conn:
            tables_after = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert "agent_budget_keys" not in tables_after
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- CRUD & isolation


async def test_key_mint_list_revoke_and_cross_tenant_isolation(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    merchant_a_id, key_a = await _make_account(sessionmaker, name="Merchant A", kaspa_address=BUYER_A_ADDR)
    _, key_b = await _make_account(sessionmaker, name="Merchant B", kaspa_address=BUYER_B_ADDR)

    create_resp = await client.post(
        "/api/agent-budgets/keys",
        headers=bearer(key_a),
        json={
            "label": "Research Agent",
            "max_per_call_sompi": 50_000_000,
            "daily_limit_sompi": 200_000_000,
            "total_limit_sompi": 1_000_000_000,
            "allowed_endpoint_slugs": ["Kaspa-Utxos", "kaspa-utxos", "weather"],
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    assert "no-store" in create_resp.headers.get("cache-control", "").lower()
    created = create_resp.json()
    raw_key = created["key"]
    item = created["item"]
    assert raw_key.startswith("kgb_")
    assert item["key_prefix"] == raw_key[:12]
    assert item["label"] == "Research Agent"
    assert item["allowed_endpoint_slugs"] == ["kaspa-utxos", "weather"]
    assert item["status"] == "active"
    assert "key_hash" not in item

    # Verify DB stores only hash, never raw key.
    async with sessionmaker() as session:
        stored = await session.get(AgentBudgetKey, uuid.UUID(item["id"]))
        assert stored is not None
        assert stored.merchant_id == merchant_a_id
        assert stored.key_hash == hash_agent_budget_key(raw_key)
        assert stored.key_prefix == raw_key[:12]

    # List returns only owner's keys and never exposes hash or raw key.
    list_a = await client.get("/api/agent-budgets/keys", headers=bearer(key_a))
    assert list_a.status_code == 200
    keys_a = list_a.json()["keys"]
    assert len(keys_a) == 1
    assert keys_a[0]["id"] == item["id"]
    assert "key_hash" not in keys_a[0]
    assert raw_key not in list_a.text

    list_b = await client.get("/api/agent-budgets/keys", headers=bearer(key_b))
    assert list_b.status_code == 200
    assert list_b.json()["keys"] == []

    # Cross-tenant revoke returns 404.
    cross_revoke = await client.post(
        f"/api/agent-budgets/keys/{item['id']}/revoke",
        headers=bearer(key_b),
    )
    assert cross_revoke.status_code == 404

    # Owner revoke is idempotent.
    rev1 = await client.post(f"/api/agent-budgets/keys/{item['id']}/revoke", headers=bearer(key_a))
    assert rev1.status_code == 200
    assert rev1.json()["item"]["status"] == "revoked"
    rev2 = await client.post(f"/api/agent-budgets/keys/{item['id']}/revoke", headers=bearer(key_a))
    assert rev2.status_code == 200
    assert rev2.json()["item"]["status"] == "revoked"


async def test_key_validation_and_max_active_cap(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, api_key = await _make_account(sessionmaker, name="Validator Account")

    # Bad cap ordering
    r1 = await client.post(
        "/api/agent-budgets/keys",
        headers=bearer(api_key),
        json={
            "label": "Bad Order",
            "max_per_call_sompi": 500,
            "daily_limit_sompi": 400,
            "total_limit_sompi": 1000,
        },
    )
    assert r1.status_code == 422

    # Boolean cap rejected
    r2 = await client.post(
        "/api/agent-budgets/keys",
        headers=bearer(api_key),
        json={
            "label": "Bool Cap",
            "max_per_call_sompi": True,
            "daily_limit_sompi": 400,
            "total_limit_sompi": 1000,
        },
    )
    assert r2.status_code == 422

    # Past expiry rejected
    r3 = await client.post(
        "/api/agent-budgets/keys",
        headers=bearer(api_key),
        json={
            "label": "Past Expiry",
            "max_per_call_sompi": 100,
            "daily_limit_sompi": 200,
            "total_limit_sompi": 300,
            "expires_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        },
    )
    assert r3.status_code == 422

    # Invalid slug rejected
    r4 = await client.post(
        "/api/agent-budgets/keys",
        headers=bearer(api_key),
        json={
            "label": "Bad Slug",
            "max_per_call_sompi": 100,
            "daily_limit_sompi": 200,
            "total_limit_sompi": 300,
            "allowed_endpoint_slugs": ["../etc/passwd"],
        },
    )
    assert r4.status_code == 422

    # Active cap enforcement
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "agent_budget_max_active_per_merchant", 2)
    for idx in range(2):
        ok = await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(api_key),
            json={
                "label": f"Key {idx}",
                "max_per_call_sompi": 100,
                "daily_limit_sompi": 200,
                "total_limit_sompi": 300,
            },
        )
        assert ok.status_code == 201
    third = await client.post(
        "/api/agent-budgets/keys",
        headers=bearer(api_key),
        json={
            "label": "Key 3",
            "max_per_call_sompi": 100,
            "daily_limit_sompi": 200,
            "total_limit_sompi": 300,
        },
    )
    assert third.status_code == 409


# ---------------------------------------------------------------- /p/{slug} enforcement


async def test_proxy_happy_path_strips_header_and_records_ledger(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
) -> None:
    ep = await seed_endpoint(sessionmaker, slug="ab-happy", price_sompi=50_000_000)
    _, buyer_api_key = await _make_account(sessionmaker, name="Buyer A", kaspa_address=BUYER_A_ADDR)
    await _fund_prepaid(sessionmaker, ep.merchant_id, BUYER_A_ADDR, 250_000_000)

    created = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(buyer_api_key),
            json={
                "label": "Happy Key",
                "max_per_call_sompi": 50_000_000,
                "daily_limit_sompi": 150_000_000,
                "total_limit_sompi": 250_000_000,
                "allowed_endpoint_slugs": ["ab-happy"],
            },
        )
    ).json()
    raw_key = created["key"]
    key_id = uuid.UUID(created["item"]["id"])

    resp = await client.get("/p/ab-happy", headers={HEADER_AGENT_BUDGET_KEY: raw_key})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True}
    assert HEADER_PREPAID_RECEIPT in resp.headers
    receipt = PrepaidReceipt.from_header(resp.headers[HEADER_PREPAID_RECEIPT])
    assert receipt.amountSompi == "50000000"
    assert receipt.balanceSompi == "200000000"
    assert receipt.status == "debited"

    # Upstream never receives X-KasGate-Agent-Key.
    assert len(upstream.requests) == 1
    assert HEADER_AGENT_BUDGET_KEY.lower() not in {k.lower() for k in upstream.requests[0].headers}

    # DB state: key counters updated, prepaid balance debited, ledger entry written.
    async with sessionmaker() as session:
        key_row = await session.get(AgentBudgetKey, key_id)
        assert key_row is not None
        assert key_row.spent_today_sompi == 50_000_000
        assert key_row.spent_total_sompi == 50_000_000
        assert key_row.last_used_at is not None

        ledger_rows = (
            (
                await session.execute(
                    select(PrepaidLedgerEntry).where(PrepaidLedgerEntry.kind == LEDGER_KIND_AGENT_BUDGET_DEBIT)
                )
            )
            .scalars()
            .all()
        )
        assert len(ledger_rows) == 1
        assert ledger_rows[0].direction == "debit"
        assert ledger_rows[0].amount_sompi == 50_000_000
        assert ledger_rows[0].balance_after_sompi == 200_000_000


async def test_proxy_rejects_unknown_revoked_expired_and_allowlist(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    ep_allowed = await seed_endpoint(sessionmaker, slug="ab-allowed", price_sompi=10_000_000)
    await seed_endpoint(
        sessionmaker,
        slug="ab-blocked",
        price_sompi=10_000_000,
        address=BUYER_B_ADDR,
    )
    _, buyer_api_key = await _make_account(sessionmaker, name="Buyer Guard", kaspa_address=BUYER_A_ADDR)
    await _fund_prepaid(sessionmaker, ep_allowed.merchant_id, BUYER_A_ADDR, 100_000_000)

    # Unknown & malformed keys -> 401
    r_bad = await client.get("/p/ab-allowed", headers={HEADER_AGENT_BUDGET_KEY: "not-a-kgb-key"})
    assert r_bad.status_code == 401
    assert r_bad.json()["code"] == "invalid_agent_key"

    r_unknown = await client.get("/p/ab-allowed", headers={HEADER_AGENT_BUDGET_KEY: "kgb_doesnotexist12345"})
    assert r_unknown.status_code == 401
    assert r_unknown.json()["code"] == "invalid_agent_key"

    # Combining with another payment header -> 400
    r_combo = await client.get(
        "/p/ab-allowed",
        headers={HEADER_AGENT_BUDGET_KEY: "kgb_abc123", "PAYMENT-SIGNATURE": "dummy"},
    )
    assert r_combo.status_code == 400

    # Create allowlisted key
    created = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(buyer_api_key),
            json={
                "label": "Scoped",
                "max_per_call_sompi": 50_000_000,
                "daily_limit_sompi": 100_000_000,
                "total_limit_sompi": 100_000_000,
                "allowed_endpoint_slugs": ["ab-allowed"],
            },
        )
    ).json()
    raw_key = created["key"]
    key_id = uuid.UUID(created["item"]["id"])

    r_disallowed = await client.get("/p/ab-blocked", headers={HEADER_AGENT_BUDGET_KEY: raw_key})
    assert r_disallowed.status_code == 403
    assert r_disallowed.json()["code"] == "endpoint_not_allowed"

    # Revoked key -> 401
    await client.post(f"/api/agent-budgets/keys/{key_id}/revoke", headers=bearer(buyer_api_key))
    r_rev = await client.get("/p/ab-allowed", headers={HEADER_AGENT_BUDGET_KEY: raw_key})
    assert r_rev.status_code == 401
    assert r_rev.json()["code"] == "agent_key_revoked"

    # Expired key -> 401 and GET list reports status="expired"
    exp_created = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(buyer_api_key),
            json={
                "label": "Expiring",
                "max_per_call_sompi": 50_000_000,
                "daily_limit_sompi": 100_000_000,
                "total_limit_sompi": 100_000_000,
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )
    ).json()
    exp_id = uuid.UUID(exp_created["item"]["id"])
    async with sessionmaker() as session:
        await session.execute(
            update(AgentBudgetKey)
            .where(AgentBudgetKey.id == exp_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=5))
        )
        await session.commit()

    list_resp = await client.get("/api/agent-budgets/keys", headers=bearer(buyer_api_key))
    by_id = {k["id"]: k for k in list_resp.json()["keys"]}
    assert by_id[str(exp_id)]["status"] == "expired"

    r_exp = await client.get("/p/ab-allowed", headers={HEADER_AGENT_BUDGET_KEY: exp_created["key"]})
    assert r_exp.status_code == 401
    assert r_exp.json()["code"] == "agent_key_expired"


async def test_proxy_caps_utc_rollover_and_tenant_balance_isolation(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    ep = await seed_endpoint(sessionmaker, slug="ab-caps", price_sompi=40_000_000)
    _, key_a = await _make_account(sessionmaker, name="Buyer A", kaspa_address=BUYER_A_ADDR)
    _, key_b = await _make_account(sessionmaker, name="Buyer B", kaspa_address=BUYER_B_ADDR)

    # Fund ONLY Buyer B's prepaid balance; Buyer A has 0 balance -> must NOT drain Buyer B!
    await _fund_prepaid(sessionmaker, ep.merchant_id, BUYER_B_ADDR, 500_000_000)

    k_a = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(key_a),
            json={
                "label": "A Key",
                "max_per_call_sompi": 50_000_000,
                "daily_limit_sompi": 100_000_000,
                "total_limit_sompi": 200_000_000,
            },
        )
    ).json()
    r_no_bal = await client.get("/p/ab-caps", headers={HEADER_AGENT_BUDGET_KEY: k_a["key"]})
    assert r_no_bal.status_code == 403
    assert r_no_bal.json()["code"] == "insufficient_prepaid_balance"

    # Per-call cap exceeded
    k_small = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(key_b),
            json={
                "label": "Small Per Call",
                "max_per_call_sompi": 30_000_000,
                "daily_limit_sompi": 100_000_000,
                "total_limit_sompi": 200_000_000,
            },
        )
    ).json()
    r_per_call = await client.get("/p/ab-caps", headers={HEADER_AGENT_BUDGET_KEY: k_small["key"]})
    assert r_per_call.status_code == 403
    assert r_per_call.json()["code"] == "per_call_limit_exceeded"

    # Daily limit (50M -> 1 call of 40M succeeds, 2nd fails), then UTC day rollover resets today's spend
    # while preserving total spend (total limit 90M -> 1 more call succeeds, 3rd call hits total_limit_exceeded).
    k_daily = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(key_b),
            json={
                "label": "Daily And Total",
                "max_per_call_sompi": 40_000_000,
                "daily_limit_sompi": 50_000_000,
                "total_limit_sompi": 90_000_000,
            },
        )
    ).json()
    daily_raw = k_daily["key"]
    daily_id = uuid.UUID(k_daily["item"]["id"])

    assert (await client.get("/p/ab-caps", headers={HEADER_AGENT_BUDGET_KEY: daily_raw})).status_code == 200
    r_daily = await client.get("/p/ab-caps", headers={HEADER_AGENT_BUDGET_KEY: daily_raw})
    assert r_daily.status_code == 403
    assert r_daily.json()["code"] == "daily_limit_exceeded"
    assert r_daily.json()["remaining_today_sompi"] == 10_000_000

    # Simulate yesterday's UTC date on the key -> list shows spent_today_sompi == 0, next call succeeds!
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    async with sessionmaker() as session:
        await session.execute(
            update(AgentBudgetKey).where(AgentBudgetKey.id == daily_id).values(spent_today_date=yesterday)
        )
        await session.commit()

    listed = (await client.get("/api/agent-budgets/keys", headers=bearer(key_b))).json()["keys"]
    found = next(k for k in listed if k["id"] == str(daily_id))
    assert found["spent_today_sompi"] == 0
    assert found["spent_total_sompi"] == 40_000_000

    assert (await client.get("/p/ab-caps", headers={HEADER_AGENT_BUDGET_KEY: daily_raw})).status_code == 200

    # Total is now 80M out of 90M; reset daily date again so daily cap wouldn't trigger -> hits total_limit_exceeded!
    async with sessionmaker() as session:
        await session.execute(
            update(AgentBudgetKey).where(AgentBudgetKey.id == daily_id).values(spent_today_date=yesterday)
        )
        await session.commit()

    r_total = await client.get("/p/ab-caps", headers={HEADER_AGENT_BUDGET_KEY: daily_raw})
    assert r_total.status_code == 403
    assert r_total.json()["code"] == "total_limit_exceeded"
    assert r_total.json()["remaining_total_sompi"] == 10_000_000


async def test_proxy_concurrency_prevents_daily_cap_bypass(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    ep = await seed_endpoint(sessionmaker, slug="ab-race", price_sompi=25_000_000)
    _, buyer_key = await _make_account(sessionmaker, name="Race Buyer", kaspa_address=BUYER_A_ADDR)
    await _fund_prepaid(sessionmaker, ep.merchant_id, BUYER_A_ADDR, 500_000_000)

    created = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(buyer_key),
            json={
                "label": "Race Key",
                "max_per_call_sompi": 25_000_000,
                "daily_limit_sompi": 50_000_000,  # Exactly 2 calls allowed!
                "total_limit_sompi": 500_000_000,
            },
        )
    ).json()
    raw_key = created["key"]
    key_id = uuid.UUID(created["item"]["id"])

    responses = await asyncio.gather(
        *[client.get("/p/ab-race", headers={HEADER_AGENT_BUDGET_KEY: raw_key}) for _ in range(6)]
    )
    ok_count = sum(1 for r in responses if r.status_code == 200)
    denied_count = sum(1 for r in responses if r.status_code == 403 and r.json()["code"] == "daily_limit_exceeded")
    assert ok_count == 2
    assert denied_count == 4

    async with sessionmaker() as session:
        key_row = await session.get(AgentBudgetKey, key_id)
        assert key_row is not None
        assert key_row.spent_today_sompi == 50_000_000
        assert key_row.spent_total_sompi == 50_000_000


async def test_proxy_failed_delivery_reverses_balance_and_key_spend(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
) -> None:
    ep = await seed_endpoint(sessionmaker, slug="ab-refund", price_sompi=30_000_000)
    _, buyer_key = await _make_account(sessionmaker, name="Refund Buyer", kaspa_address=BUYER_A_ADDR)
    bal = await _fund_prepaid(sessionmaker, ep.merchant_id, BUYER_A_ADDR, 100_000_000)

    created = (
        await client.post(
            "/api/agent-budgets/keys",
            headers=bearer(buyer_key),
            json={
                "label": "Refund Key",
                "max_per_call_sompi": 30_000_000,
                "daily_limit_sompi": 60_000_000,
                "total_limit_sompi": 100_000_000,
            },
        )
    ).json()
    raw_key = created["key"]
    key_id = uuid.UUID(created["item"]["id"])

    # Case 1: Upstream returns 500 -> both prepaid balance and key spend reversed.
    upstream.handler = lambda _req: httpx.Response(500, json={"error": "boom"})
    r500 = await client.get("/p/ab-refund", headers={HEADER_AGENT_BUDGET_KEY: raw_key})
    assert r500.status_code == 500
    rec500 = PrepaidReceipt.from_header(r500.headers[HEADER_PREPAID_RECEIPT])
    assert rec500.status == "refunded"
    assert rec500.balanceSompi == "100000000"

    # Case 2: Upstream connection error -> 502 and reversed.
    def _raise_connect(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream unreachable", request=req)

    upstream.handler = _raise_connect
    r502 = await client.get("/p/ab-refund", headers={HEADER_AGENT_BUDGET_KEY: raw_key})
    assert r502.status_code == 502
    rec502 = PrepaidReceipt.from_header(r502.headers[HEADER_PREPAID_RECEIPT])
    assert rec502.status == "refunded"
    assert rec502.balanceSompi == "100000000"

    async with sessionmaker() as session:
        key_row = await session.get(AgentBudgetKey, key_id)
        bal_row = await session.get(PrepaidBalance, bal.id)
        assert key_row is not None and bal_row is not None
        assert key_row.spent_today_sompi == 0
        assert key_row.spent_total_sompi == 0
        assert bal_row.balance_sompi == 100_000_000
        assert bal_row.debited_sompi == 0

        refund_rows = (
            (
                await session.execute(
                    select(PrepaidLedgerEntry).where(PrepaidLedgerEntry.kind == LEDGER_KIND_AGENT_BUDGET_REFUND)
                )
            )
            .scalars()
            .all()
        )
        assert len(refund_rows) == 2
        assert all(r.direction == "credit" and r.amount_sompi == 30_000_000 for r in refund_rows)
