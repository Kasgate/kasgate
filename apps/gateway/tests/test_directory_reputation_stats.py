"""Public 30-day listing statistics on the directory and the per-slug catalog detail."""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import create_app
from app.models import (
    PREPAID_DEBIT_DEBITED,
    PREPAID_DEBIT_REFUNDED,
    PrepaidBalance,
    PrepaidDebit,
    SellerReputation,
    Settlement,
    SettlementStatus,
    TrialCall,
    TrialUsage,
)
from app.reputation import recompute_reputation
from app.schemas import CatalogEndpoint, DirectoryManifest
from tests.conftest import MERCHANT_ADDRESS, TREASURY, Seed, seed_endpoint
from tests.test_reputation import MIN_FEE, NOW, OTHER_MERCHANT, add_calls, payer

THRESHOLDS = {"min_paid_calls_30d": 20, "min_distinct_payers_30d": 5, "min_calls_per_distinct_payer": 3}


async def listing(
    client: httpx.AsyncClient, redis: Any, maker: async_sessionmaker[AsyncSession], slug: str = "weather"
) -> dict[str, Any]:
    await recompute_reputation(maker, now=NOW)
    await redis.delete("kasgate:directory:v4", "kasgate:catalog:v4")
    directory_response = await client.get("/v1/directory")
    assert directory_response.status_code == 200
    directory = directory_response.json()
    DirectoryManifest.model_validate(directory)
    entry: dict[str, Any] = next(e for e in directory["endpoints"] if e["slug"] == slug)
    detail = (await client.get(f"/v1/catalog/{slug}")).json()
    CatalogEndpoint.model_validate(detail)
    fields = ("paid_calls_30d", "success_rate_30d", "is_new", "reputation_thresholds")
    for field in fields:
        assert detail[field] == entry[field]
    assert entry["reputation_thresholds"] == THRESHOLDS
    assert "latency_p50_ms" not in entry and "latency_p50_ms" not in detail
    return entry


def stats(entry: dict[str, Any]) -> tuple[int, float | None, bool]:
    return entry["paid_calls_30d"], entry["success_rate_30d"], entry["is_new"]


async def add_prepaid(
    maker: async_sessionmaker[AsyncSession],
    seed: Seed,
    who: str,
    status: str,
    upstream: int | None,
    amount: int = MIN_FEE,
) -> None:
    async with maker() as session:
        balance = PrepaidBalance(
            merchant_id=seed.merchant_id, payer_address=who, payer_public_key=uuid.uuid4().hex + uuid.uuid4().hex
        )
        session.add(balance)
        await session.flush()
        session.add(
            PrepaidDebit(
                balance_id=balance.id,
                merchant_id=seed.merchant_id,
                endpoint_id=seed.endpoint_id,
                nonce=uuid.uuid4().hex,
                payer_address=who,
                amount_sompi=amount,
                status=status,
                refunded_at=NOW - timedelta(days=1) if status == PREPAID_DEBIT_REFUNDED else None,
                request_method="GET",
                request_path="/p/weather",
                upstream_status_code=upstream,
                created_at=NOW - timedelta(days=1),
            )
        )
        await session.commit()


async def test_no_calls_returns_null_success_rate(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    assert stats(await listing(client, redis, sessionmaker)) == (0, None, True)
    async with sessionmaker() as session:
        session.add(
            SellerReputation(
                seller_id=seeded.merchant_id,
                endpoint_slug=seeded.slug,
                counted_calls_30d=0,
                distinct_payers_30d=0,
                tenure_days=0,
                updated_at=NOW,
            )
        )
        await session.commit()
    await redis.delete("kasgate:directory:v4", "kasgate:catalog:v4")
    entry = (await client.get("/v1/directory")).json()["endpoints"][0]
    assert stats(entry) == (0, None, True)


async def test_only_real_paid_calls_count_and_failed_deliveries_lower_success(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    await add_calls(sessionmaker, seeded, payer(1), 1, status=200)
    await add_calls(sessionmaker, seeded, payer(2), 1, status=404)
    await add_calls(sessionmaker, seeded, payer(3), 1, status=502)
    await add_calls(sessionmaker, seeded, payer(4), 3, state=SettlementStatus.PENDING)
    await add_calls(sessionmaker, seeded, payer(5), 3, state=SettlementStatus.REJECTED)
    await add_calls(sessionmaker, seeded, MERCHANT_ADDRESS, 2)
    await add_calls(sessionmaker, seeded, TREASURY, 2)
    # A settled call without a recorded upstream response is not a counted reputation event.
    await add_calls(sessionmaker, seeded, payer(6), 1)
    async with sessionmaker() as session:
        await session.execute(
            update(Settlement).where(Settlement.payer_address == payer(6)).values(upstream_status_code=None)
        )
        usage = TrialUsage(
            endpoint_id=seeded.endpoint_id,
            merchant_id=seeded.merchant_id,
            payer_address=payer(7),
            payer_public_key="ab" * 32,
            calls_used=1,
        )
        session.add(usage)
        await session.flush()
        session.add(
            TrialCall(
                usage_id=usage.id,
                endpoint_id=seeded.endpoint_id,
                merchant_id=seeded.merchant_id,
                nonce=uuid.uuid4().hex,
                payer_address=payer(7),
                request_method="GET",
                request_path="/p/weather",
                upstream_status_code=200,
                created_at=NOW - timedelta(days=1),
            )
        )
        await session.commit()

    await add_prepaid(sessionmaker, seeded, payer(8), PREPAID_DEBIT_DEBITED, 200)
    # Refunded failed deliveries remain failed attempts, as in the existing reputation calculation.
    await add_prepaid(sessionmaker, seeded, payer(9), PREPAID_DEBIT_REFUNDED, 502)
    await add_prepaid(sessionmaker, seeded, payer(10), PREPAID_DEBIT_REFUNDED, None)
    await add_prepaid(sessionmaker, seeded, payer(11), PREPAID_DEBIT_DEBITED, None)
    await add_prepaid(sessionmaker, seeded, payer(12), PREPAID_DEBIT_DEBITED, 200, amount=1)

    entry = await listing(client, redis, sessionmaker)
    assert stats(entry) == (5, pytest.approx(3 / 5), True)
    assert entry["paid_calls_30d"] == entry["reputation"]["paid_calls_30d"]
    assert entry["success_rate_30d"] == entry["reputation"]["success_rate"]


async def test_thirty_day_window_includes_the_boundary_and_excludes_older_calls(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    boundary = NOW - timedelta(days=30)
    await add_calls(sessionmaker, seeded, payer(1), 1, at=boundary - timedelta(microseconds=1))
    await add_prepaid(sessionmaker, seeded, payer(2), PREPAID_DEBIT_DEBITED, 200)
    await add_prepaid(sessionmaker, seeded, payer(3), PREPAID_DEBIT_DEBITED, 500)
    async with sessionmaker() as session:
        await session.execute(
            update(PrepaidDebit)
            .where(PrepaidDebit.payer_address == payer(2))
            .values(created_at=boundary - timedelta(microseconds=1))
        )
        await session.execute(
            update(PrepaidDebit).where(PrepaidDebit.payer_address == payer(3)).values(created_at=boundary)
        )
        await session.commit()
    assert stats(await listing(client, redis, sessionmaker)) == (1, 0.0, True)

    await add_calls(sessionmaker, seeded, payer(4), 1, at=boundary)
    assert stats(await listing(client, redis, sessionmaker)) == (2, 0.5, True)

    await recompute_reputation(sessionmaker, now=NOW + timedelta(days=31))
    await redis.delete("kasgate:directory:v4", "kasgate:catalog:v4")
    assert stats((await client.get("/v1/directory")).json()["endpoints"][0]) == (0, None, True)


@pytest.mark.parametrize(
    ("calls", "payers", "is_new"),
    [(19, 5, True), (20, 4, True), (20, 5, False)],
)
async def test_is_new_uses_existing_reputation_minimums(
    client: httpx.AsyncClient,
    redis: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    calls: int,
    payers: int,
    is_new: bool,
) -> None:
    distribution = [3] * payers
    distribution[0] += calls - sum(distribution)
    for i, count in enumerate(distribution):
        await add_calls(sessionmaker, seeded, payer(i), count)
    entry = await listing(client, redis, sessionmaker)
    assert stats(entry) == (calls, 1.0, is_new)
    assert (entry["reputation"]["score"] is None) is is_new


async def test_directory_reputation_reads_do_not_grow_with_listings(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    await add_calls(sessionmaker, seeded, payer(1), 1)
    engine = sessionmaker.kw["bind"]
    engine = getattr(engine, "sync_engine", engine)

    async def queries() -> list[str]:
        await recompute_reputation(sessionmaker, now=NOW)
        await redis.delete("kasgate:directory:v4")
        seen: list[str] = []

        def record(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
            seen.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            response = await client.get("/v1/directory")
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert response.status_code == 200
        return seen

    first = await queries()
    other = await seed_endpoint(sessionmaker, slug="other", address=OTHER_MERCHANT)
    third = await seed_endpoint(sessionmaker, slug="third", address="kaspatest:qpthird0merchant0address")
    await add_calls(sessionmaker, other, payer(2), 1)
    await add_calls(sessionmaker, third, payer(3), 1)
    second = await queries()
    assert len(first) == len(second)
    assert sum("FROM seller_reputation" in q for q in second) == 1

    cached = await client.get("/v1/directory")
    fresh_copy = cached.json()
    for entry in fresh_copy["endpoints"]:
        assert entry["paid_calls_30d"] == 1
    second_cached = await client.get("/v1/directory")
    assert second_cached.content == cached.content


def test_live_openapi_documents_listing_reputation_stats() -> None:
    doc = create_app().openapi()
    schemas = doc["components"]["schemas"]
    for name in ("DirectoryEntry", "CatalogEndpoint"):
        props = schemas[name]["properties"]
        assert props["paid_calls_30d"]["type"] == "integer"
        assert {t["type"] for t in props["success_rate_30d"]["anyOf"]} == {"number", "null"}
        assert props["is_new"]["type"] == "boolean"
        assert props["reputation_thresholds"]["$ref"].endswith("/ReputationThresholds")
        assert "latency_p50_ms" not in props
    directory = schemas["DirectoryEntry"]["properties"]
    assert directory["paid_calls_30d"]["minimum"] == 0
