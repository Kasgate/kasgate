"""kasgate-reputation-v1: the score formula, the anti-farming rules, the recompute job and the catalog filter."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
from sqlalchemy import Table, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import (
    PREPAID_DEBIT_DEBITED,
    PrepaidBalance,
    PrepaidDebit,
    SellerReputation,
    Settlement,
    SettlementStatus,
)
from app.reputation import (
    ReputationResult,
    ReputationStats,
    _row,
    _store_reputation,
    compute_reputation,
    load_reputation,
    recompute_reputation,
)
from tests.conftest import MERCHANT_ADDRESS, PAYER_ADDRESS, TREASURY, Seed, seed_endpoint

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
DAY = NOW - timedelta(days=1)
OTHER_MERCHANT = "kaspatest:qpother0merchant0address"


def payer(index: int) -> str:
    return f"kaspatest:payer{index:04d}"


async def add_calls(
    maker: async_sessionmaker[AsyncSession],
    seed: Seed,
    who: str,
    count: int,
    *,
    status: int = 200,
    at: datetime = DAY,
    state: SettlementStatus = SettlementStatus.SETTLED,
    merchant_address: str = MERCHANT_ADDRESS,
) -> None:
    async with maker() as session:
        for i in range(count):
            when = at + timedelta(seconds=i)
            session.add(
                Settlement(
                    tx_id=uuid.uuid4().hex + uuid.uuid4().hex,
                    endpoint_id=seed.endpoint_id,
                    merchant_id=seed.merchant_id,
                    network="kaspa:testnet-10",
                    payer_address=who,
                    merchant_address=merchant_address,
                    treasury_address=TREASURY,
                    amount_sompi=2_000_000_000,
                    merchant_amount_sompi=1_970_000_000,
                    fee_amount_sompi=30_000_000,
                    status=state,
                    request_method="GET",
                    request_path="/p/weather",
                    upstream_status_code=status,
                    payment_nonce=uuid.uuid4().hex,
                    created_at=when,
                    settled_at=when if state is SettlementStatus.SETTLED else None,
                )
            )
        await session.commit()


async def seller_row(maker: async_sessionmaker[AsyncSession], seed: Seed, slug: str | None = None):  # type: ignore[no-untyped-def]
    await recompute_reputation(maker, now=NOW)
    async with maker() as session:
        sellers, by_slug = await load_reputation(session)
    return sellers.get(seed.merchant_id) if slug is None else by_slug.get(slug)


def test_formula_matches_the_spec() -> None:
    low = compute_reputation(ReputationStats(counted_calls=20, successes=20, distinct_payers=5, tenure_days=0))
    # reliability 29/30, diversity log10(6)/2, tenure 0 -> 100 * (0.6 * 0.96667 + 0.25 * 0.38907)
    assert low.score == 68
    assert low.success_rate == 1.0
    top = compute_reputation(ReputationStats(counted_calls=100, successes=90, distinct_payers=100, tenure_days=400))
    # reliability 99/110 = 0.9, diversity capped at 1, tenure capped at 1 -> 54 + 25 + 15
    assert top.score == 94
    half = compute_reputation(ReputationStats(counted_calls=40, successes=40, distinct_payers=10, tenure_days=45))
    assert half.score == round(100 * (0.6 * 49 / 50 + 0.25 * (1.0413927 / 2) + 0.15 * 0.5))


def test_score_is_null_until_five_payers_and_twenty_calls() -> None:
    assert (
        compute_reputation(ReputationStats(counted_calls=50, successes=50, distinct_payers=4, tenure_days=90)).score
        is None
    )
    assert (
        compute_reputation(ReputationStats(counted_calls=19, successes=19, distinct_payers=9, tenure_days=90)).score
        is None
    )
    assert (
        compute_reputation(ReputationStats(counted_calls=20, successes=20, distinct_payers=5, tenure_days=90)).score
        is not None
    )
    assert (
        compute_reputation(ReputationStats(counted_calls=0, successes=0, distinct_payers=0, tenure_days=0)).success_rate
        is None
    )


async def test_recompute_null_then_scored(sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed) -> None:
    for i in range(4):
        await add_calls(sessionmaker, seeded, payer(i), 5)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.score, row.counted_calls_30d, row.distinct_payers_30d) == (None, 20, 4)
    await add_calls(sessionmaker, seeded, payer(9), 3)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.score, row.counted_calls_30d, row.distinct_payers_30d) == (68, 23, 5)
    assert row.tenure_days == 1
    endpoint_row = await seller_row(sessionmaker, seeded, "weather")
    assert endpoint_row is not None
    assert endpoint_row.score == row.score


async def test_self_pay_and_own_addresses_are_excluded(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    for i in range(5):
        await add_calls(sessionmaker, seeded, payer(i), 4)
    await add_calls(sessionmaker, seeded, MERCHANT_ADDRESS, 10)  # the payout address
    await add_calls(sessionmaker, seeded, TREASURY, 10)  # the treasury address
    await add_calls(sessionmaker, seeded, OTHER_MERCHANT, 3, merchant_address=OTHER_MERCHANT)  # a past payout address
    await add_calls(sessionmaker, seeded, OTHER_MERCHANT, 10)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.counted_calls_30d, row.distinct_payers_30d) == (20, 5)


async def test_per_payer_daily_cap_is_twenty(sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed) -> None:
    await add_calls(sessionmaker, seeded, payer(1), 30)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.counted_calls_30d, row.distinct_payers_30d) == (20, 1)
    await add_calls(sessionmaker, seeded, payer(1), 30, at=DAY - timedelta(days=1))  # a new UTC day counts again
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert row.counted_calls_30d == 40


async def test_payer_is_distinct_only_with_three_counted_calls(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    await add_calls(sessionmaker, seeded, payer(1), 2)
    await add_calls(sessionmaker, seeded, payer(2), 3)
    await add_calls(sessionmaker, seeded, payer(3), 1)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.counted_calls_30d, row.distinct_payers_30d) == (6, 1)


async def test_only_settled_paid_calls_in_the_window_count(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    await add_calls(sessionmaker, seeded, payer(1), 5, state=SettlementStatus.PENDING)
    await add_calls(sessionmaker, seeded, payer(2), 5, state=SettlementStatus.REJECTED)
    await add_calls(sessionmaker, seeded, payer(3), 5, at=NOW - timedelta(days=45))
    await add_calls(sessionmaker, seeded, payer(4), 4, status=502)
    await add_calls(sessionmaker, seeded, payer(4), 6, status=404)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert row.counted_calls_30d == 10
    assert row.success_rate == pytest.approx(0.6)  # 502 is a failure, 404 is a success


MIN_FEE = 20_000_000


async def add_debits(
    maker: async_sessionmaker[AsyncSession], seed: Seed, who: str, count: int, amount: int = MIN_FEE
) -> None:
    async with maker() as session:
        balance = PrepaidBalance(
            merchant_id=seed.merchant_id, payer_address=who, payer_public_key=uuid.uuid4().hex + uuid.uuid4().hex
        )
        session.add(balance)
        await session.flush()
        for i in range(count):
            session.add(
                PrepaidDebit(
                    balance_id=balance.id,
                    merchant_id=seed.merchant_id,
                    endpoint_id=seed.endpoint_id,
                    nonce=uuid.uuid4().hex,
                    payer_address=who,
                    amount_sompi=amount,
                    status=PREPAID_DEBIT_DEBITED,
                    request_method="GET",
                    request_path="/p/weather",
                    upstream_status_code=200,
                    created_at=DAY + timedelta(seconds=i),
                )
            )
        await session.commit()


async def test_fee_floor_on_prepaid_debits(sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed) -> None:
    for i in range(5):
        await add_debits(sessionmaker, seeded, payer(i), 4, amount=1)
    row = await seller_row(sessionmaker, seeded)
    assert row is None  # 1-sompi debits never count
    for i in range(5):
        await add_debits(sessionmaker, seeded, payer(i + 10), 4, amount=MIN_FEE)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.counted_calls_30d, row.distinct_payers_30d) == (20, 5)


async def test_fee_floor_on_settlements_including_exact_v2_self_pay(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    async with sessionmaker() as session:
        for who, count in [(payer(1), 5), (MERCHANT_ADDRESS, 5)]:
            for i in range(count):
                when = DAY + timedelta(seconds=i)
                session.add(
                    Settlement(
                        tx_id=uuid.uuid4().hex + uuid.uuid4().hex,
                        endpoint_id=seeded.endpoint_id,
                        merchant_id=seeded.merchant_id,
                        network="kaspa:testnet-10",
                        payment_scheme="kaspa-exact-v2",
                        payment_identifier="v2proof" + uuid.uuid4().hex,
                        payment_nonce=None,
                        request_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                        payer_address=who,
                        merchant_address=MERCHANT_ADDRESS,
                        treasury_address=None,
                        amount_sompi=20_000_000,
                        merchant_amount_sompi=20_000_000,
                        fee_amount_sompi=0,
                        status=SettlementStatus.SETTLED,
                        request_method="GET",
                        request_path="/p/weather",
                        upstream_status_code=200,
                        created_at=when,
                        settled_at=when,
                    )
                )
        await session.commit()
    assert await seller_row(sessionmaker, seeded) is None  # fee 0: nothing counts


async def test_treasury_payer_excluded_for_prepaid_only_seller(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    for i in range(5):
        await add_debits(sessionmaker, seeded, payer(i), 4)
    await add_debits(sessionmaker, seeded, TREASURY, 6)
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.counted_calls_30d, row.distinct_payers_30d) == (20, 5)


async def test_seller_reputation_unique_indexes_and_rebuild(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    from sqlalchemy.exc import IntegrityError

    for i in range(5):
        await add_calls(sessionmaker, seeded, payer(i), 4)
    await recompute_reputation(sessionmaker, now=NOW)
    await recompute_reputation(sessionmaker, now=NOW)  # a rebuild over existing rows
    async with sessionmaker() as session:
        for slug in (None, "weather"):
            session.add(
                SellerReputation(
                    seller_id=seeded.merchant_id,
                    endpoint_slug=slug,
                    counted_calls_30d=0,
                    distinct_payers_30d=0,
                    tenure_days=0,
                    updated_at=NOW,
                )
            )
            with pytest.raises(IntegrityError):
                await session.flush()
            await session.rollback()


async def test_prepaid_debits_count(sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed) -> None:
    async with sessionmaker() as session:
        balance = PrepaidBalance(merchant_id=seeded.merchant_id, payer_address=payer(1), payer_public_key="ab" * 32)
        session.add(balance)
        await session.flush()
        for i, code in enumerate([200, 200, 500, None]):
            session.add(
                PrepaidDebit(
                    balance_id=balance.id,
                    merchant_id=seeded.merchant_id,
                    endpoint_id=seeded.endpoint_id,
                    nonce=uuid.uuid4().hex,
                    payer_address=payer(1),
                    amount_sompi=MIN_FEE,
                    status=PREPAID_DEBIT_DEBITED,
                    request_method="GET",
                    request_path="/p/weather",
                    upstream_status_code=code,
                    created_at=DAY + timedelta(seconds=i),
                )
            )
        await session.commit()
    row = await seller_row(sessionmaker, seeded)
    assert row is not None
    assert (row.counted_calls_30d, row.distinct_payers_30d) == (3, 1)  # the in-flight debit has no status yet
    assert row.success_rate == pytest.approx(2 / 3)


async def test_catalog_directory_fields_and_min_score(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    newbie = await seed_endpoint(sessionmaker, slug="newbie", address=OTHER_MERCHANT)
    for i in range(5):
        await add_calls(sessionmaker, seeded, payer(i), 4)
    await add_calls(sessionmaker, newbie, PAYER_ADDRESS, 3)
    await recompute_reputation(sessionmaker, now=NOW)

    page = (await client.get("/v1/catalog")).json()
    items = {item["slug"]: item for item in page["items"]}
    scored = items["weather"]["reputation"]
    assert scored["score"] is not None
    assert (scored["paid_calls_30d"], scored["distinct_payers_30d"]) == (20, 5)
    assert scored["success_rate"] == 1.0
    assert scored["updated_at"].endswith("Z") or "+" in scored["updated_at"]
    assert items["weather"]["seller"]["reputation"]["score"] == scored["score"]
    assert items["newbie"]["reputation"]["score"] is None
    assert items["newbie"]["reputation"]["paid_calls_30d"] == 3
    assert items["newbie"]["seller"]["display_name"] == "Acme"

    directory = {e["slug"]: e for e in (await client.get("/v1/directory")).json()["endpoints"]}
    assert directory["weather"]["reputation"]["score"] == scored["score"]
    assert directory["newbie"]["seller"]["reputation"]["score"] is None

    for path in ("/v1/catalog", "/.well-known/x402"):
        low = (await client.get(path, params={"min_score": 1})).json()
        assert [item["slug"] for item in low["items"]] == ["weather"]  # null scores are excluded
        assert (await client.get(path, params={"min_score": 100})).json()["items"] == []
        assert (await client.get(path, params={"min_score": 0})).json()["items"][0]["slug"] == "weather"
        for bad in ("-1", "101", "abc", "1.5", ""):
            assert (await client.get(path, params={"min_score": bad})).status_code == 422


async def reputation_snapshot(
    maker: async_sessionmaker[AsyncSession],
) -> dict[tuple[uuid.UUID, str | None], tuple[uuid.UUID, int]]:
    async with maker() as session:
        rows = (await session.execute(select(SellerReputation))).scalars().all()
    snapshot = {(row.seller_id, row.endpoint_slug): (row.id, row.counted_calls_30d) for row in rows}
    assert len(snapshot) == len(rows)
    return snapshot


async def test_repeated_recompute_updates_rows_and_removes_stale_ones(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    await add_calls(sessionmaker, seeded, payer(0), 3)
    async with sessionmaker() as session:
        for slug in (None, "weather", "stale"):
            session.add(
                SellerReputation(
                    seller_id=seeded.merchant_id,
                    endpoint_slug=slug,
                    counted_calls_30d=0,
                    distinct_payers_30d=0,
                    tenure_days=0,
                    updated_at=NOW - timedelta(hours=1),
                )
            )
        await session.commit()
    before = await reputation_snapshot(sessionmaker)

    assert await recompute_reputation(sessionmaker, now=NOW) == 2
    assert await recompute_reputation(sessionmaker, now=NOW) == 2
    expected = {
        (seeded.merchant_id, None): (before[(seeded.merchant_id, None)][0], 3),
        (seeded.merchant_id, "weather"): (before[(seeded.merchant_id, "weather")][0], 3),
    }
    assert await reputation_snapshot(sessionmaker) == expected

    await add_calls(sessionmaker, seeded, payer(1), 2)
    assert await recompute_reputation(sessionmaker, now=NOW) == 2
    assert await reputation_snapshot(sessionmaker) == {key: (value[0], 5) for key, value in expected.items()}

    assert await recompute_reputation(sessionmaker, now=NOW + timedelta(days=31)) == 0
    assert await reputation_snapshot(sessionmaker) == {}


@pytest.mark.parametrize("existing_rows", [False, True])
async def test_concurrent_recompute_is_serialized(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    existing_rows: bool,
) -> None:
    await add_calls(sessionmaker, seeded, payer(0), 3)
    if existing_rows:
        await recompute_reputation(sessionmaker, now=NOW)

    original_commit = AsyncSession.commit
    reached = asyncio.Event()
    release = asyncio.Event()
    first_commit = True

    async def gated_commit(self: AsyncSession) -> None:
        nonlocal first_commit
        if first_commit:
            first_commit = False
            reached.set()
            await release.wait()
        await original_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", gated_commit)
    tasks = [asyncio.create_task(recompute_reputation(sessionmaker, now=NOW))]
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        tasks.append(asyncio.create_task(recompute_reputation(sessionmaker, now=NOW)))
        async with asyncio.timeout(10):
            while True:
                async with sessionmaker() as session:
                    waiting = await session.scalar(
                        text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                    )
                if waiting or tasks[1].done():
                    break
                await asyncio.sleep(0.02)
        release.set()
        assert await asyncio.wait_for(asyncio.gather(*tasks), timeout=10) == [2, 2]
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        monkeypatch.setattr(AsyncSession, "commit", original_commit)

    snapshot = await reputation_snapshot(sessionmaker)
    assert {key: value[1] for key, value in snapshot.items()} == {
        (seeded.merchant_id, None): 3,
        (seeded.merchant_id, "weather"): 3,
    }


async def test_sqlite_reputation_upsert() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        table = cast(Table, SellerReputation.__table__)
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE merchants (id CHAR(32) PRIMARY KEY)")
            await connection.run_sync(table.create)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        seller = uuid.uuid4()

        def rows(count: int, slugs: tuple[str | None, ...]) -> list[SellerReputation]:
            result = compute_reputation(
                ReputationStats(counted_calls=count, successes=count, distinct_payers=1, tenure_days=1)
            )
            assert isinstance(result, ReputationResult)
            return [_row(seller, slug, result, NOW) for slug in slugs]

        async with maker() as session:
            await _store_reputation(session, rows(3, (None, "weather", "stale")))
            await session.commit()
        before = await reputation_snapshot(maker)
        async with maker() as session:
            await _store_reputation(session, rows(4, (None, "weather")))
            await session.commit()
        assert await reputation_snapshot(maker) == {
            (seller, None): (before[(seller, None)][0], 4),
            (seller, "weather"): (before[(seller, "weather")][0], 4),
        }
    finally:
        await engine.dispose()


async def test_reputation_lock_timeout_skips_recompute_and_next_run_succeeds(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.reputation import _RECOMPUTE_LOCK_KEY

    await add_calls(sessionmaker, seeded, payer(0), 3)
    original_execute = AsyncSession.execute
    statements: list[str] = []
    observed: list[str] = []

    async def shortened(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        sql = str(statement)
        statements.append(sql)
        if sql == "SET LOCAL lock_timeout = '30s'" and hold:
            statement = text("SET LOCAL lock_timeout = '50ms'")
        result = await original_execute(self, statement, *args, **kwargs)
        if "set_config('lock_timeout'" in sql:
            observed.append(str(await self.scalar(text("SELECT current_setting('lock_timeout')"))))
        return result

    hold = True
    monkeypatch.setattr(AsyncSession, "execute", shortened)
    async with sessionmaker() as blocker:
        await blocker.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _RECOMPUTE_LOCK_KEY})
        with caplog.at_level(logging.WARNING, logger="kasgate.reputation"):
            assert await asyncio.wait_for(recompute_reputation(sessionmaker, now=NOW), timeout=10) == 0
        await blocker.rollback()
    assert "SET LOCAL lock_timeout = '30s'" in statements
    assert any("reputation recompute skipped" in record.message for record in caplog.records)

    hold = False
    assert await recompute_reputation(sessionmaker, now=NOW) == 2
    assert len(observed) == 1 and observed[0] != "30s"
