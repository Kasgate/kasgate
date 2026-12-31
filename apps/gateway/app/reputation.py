"""Seller reputation (kasgate-reputation-v1): scoring, the 15-minute recompute job and its read helpers."""

import asyncio
import logging
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models import SellerReputation

logger = logging.getLogger("kasgate.reputation")

WINDOW_DAYS: Final = 30
# Transaction-scoped lock shared by every gateway worker (ASCII "kgreputa").
_RECOMPUTE_LOCK_KEY: Final = int.from_bytes(b"kgreputa", "big")
_UPDATE_FIELDS: Final = (
    "score",
    "success_rate",
    "counted_calls_30d",
    "distinct_payers_30d",
    "tenure_days",
    "updated_at",
)
MAX_CALLS_PER_PAYER_PER_DAY: Final = 20
MIN_CALLS_FOR_DISTINCT_PAYER: Final = 3
MIN_DISTINCT_PAYERS_FOR_SCORE: Final = 5
MIN_COUNTED_CALLS_FOR_SCORE: Final = 20
PRIOR_SUCCESSES: Final = 9
PRIOR_CALLS: Final = 10
TENURE_FULL_DAYS: Final = 90

# Every settled paid call: an on-chain settlement with a proven payer, or a prepaid debit. Trials, 402s, unsettled
# payments and calls without a recorded upstream status are not events. `ev` rows carry the payer, the call time and
# whether the call succeeded (upstream status below 500).
_EVENTS_SQL = """
WITH ev AS (
    SELECT s.id, s.merchant_id, e.slug, s.payer_address AS payer, s.settled_at AS ts,
           (s.upstream_status_code < 500) AS ok
    FROM settlements s JOIN endpoints e ON e.id = s.endpoint_id
    WHERE s.status = 'settled' AND s.payer_address IS NOT NULL
      AND s.upstream_status_code IS NOT NULL AND s.settled_at IS NOT NULL
      AND s.fee_amount_sompi >= :min_fee
    UNION ALL
    SELECT d.id, d.merchant_id, e.slug, d.payer_address, d.created_at, (d.upstream_status_code < 500)
    FROM prepaid_debits d JOIN endpoints e ON e.id = d.endpoint_id
    WHERE d.status IN ('debited', 'refunded') AND d.upstream_status_code IS NOT NULL
      AND d.amount_sompi >= :min_fee
),
own AS (
    SELECT id AS merchant_id, kaspa_address AS address FROM merchants
    UNION SELECT merchant_id, merchant_address FROM settlements
    UNION SELECT merchant_id, treasury_address FROM settlements WHERE treasury_address IS NOT NULL
),
clean AS (
    SELECT ev.* FROM ev
    WHERE ev.payer <> :treasury
      AND NOT EXISTS (SELECT 1 FROM own WHERE own.merchant_id = ev.merchant_id AND own.address = ev.payer)
)
"""

_COUNTED_SQL = (
    _EVENTS_SQL  # noqa: S608
    + """
, ranked AS (
    SELECT clean.*, row_number() OVER (
        PARTITION BY merchant_id, payer, (ts AT TIME ZONE 'UTC')::date ORDER BY ts, id
    ) AS rn
    FROM clean WHERE ts >= :since
)
SELECT merchant_id, slug, payer, count(*) AS calls, count(*) FILTER (WHERE ok) AS successes
FROM ranked WHERE rn <= :daily_cap
GROUP BY merchant_id, slug, payer
"""
)

_FIRST_SQL = _EVENTS_SQL + "SELECT merchant_id, slug, min(ts) AS first_ts FROM clean GROUP BY merchant_id, slug"  # noqa: S608


class ReputationStats(BaseModel):
    """Inputs of one score: counted calls after the anti-farming rules, in the rolling window."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    counted_calls: int
    successes: int
    distinct_payers: int
    tenure_days: int


class ReputationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    score: int | None
    success_rate: float | None
    counted_calls: int
    distinct_payers: int
    tenure_days: int


def compute_reputation(stats: ReputationStats) -> ReputationResult:
    reliability = (stats.successes + PRIOR_SUCCESSES) / (stats.counted_calls + PRIOR_CALLS)
    diversity = min(1.0, math.log10(1 + stats.distinct_payers) / 2)
    tenure = min(1.0, stats.tenure_days / TENURE_FULL_DAYS)
    score: int | None = None
    if stats.distinct_payers >= MIN_DISTINCT_PAYERS_FOR_SCORE and stats.counted_calls >= MIN_COUNTED_CALLS_FOR_SCORE:
        score = round(100 * (0.60 * reliability + 0.25 * diversity + 0.15 * tenure))
    return ReputationResult(
        score=score,
        success_rate=None if stats.counted_calls == 0 else stats.successes / stats.counted_calls,
        counted_calls=stats.counted_calls,
        distinct_payers=stats.distinct_payers,
        tenure_days=stats.tenure_days,
    )


@dataclass
class _Tally:
    calls: int = 0
    successes: int = 0
    payer_calls: defaultdict[str, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, payer: str, calls: int, successes: int) -> None:
        self.calls += calls
        self.successes += successes
        self.payer_calls[payer] += calls

    @property
    def distinct(self) -> int:
        return sum(1 for n in self.payer_calls.values() if n >= MIN_CALLS_FOR_DISTINCT_PAYER)


def _is_lock_timeout(exc: DBAPIError) -> bool:
    original = exc.orig
    codes = (
        getattr(original, "sqlstate", None),
        getattr(original, "pgcode", None),
        getattr(getattr(original, "__cause__", None), "sqlstate", None),
    )
    return "55P03" in codes


async def recompute_reputation(maker: async_sessionmaker[AsyncSession], *, now: datetime | None = None) -> int:
    """Rebuild every seller_reputation row from the source tables; returns the number of rows written."""
    settings = get_settings()
    params = {"min_fee": settings.min_output_sompi, "treasury": settings.kasgate_treasury_address}
    async with maker() as session:
        if session.get_bind().dialect.name == "postgresql":
            # Serialize before reading source data so a waiting worker computes the latest state.
            previous_timeout = str(await session.scalar(text("SELECT current_setting('lock_timeout')")))
            await session.execute(text("SET LOCAL lock_timeout = '30s'"))
            try:
                await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _RECOMPUTE_LOCK_KEY})
            except DBAPIError as exc:
                if not _is_lock_timeout(exc):
                    raise
                await session.rollback()
                logger.warning("reputation recompute skipped: timed out waiting for the advisory lock")
                return 0
            await session.execute(
                text("SELECT set_config('lock_timeout', :previous, true)"), {"previous": previous_timeout}
            )
        moment = now or datetime.now(UTC)
        since = moment - timedelta(days=WINDOW_DAYS)
        counted = (
            await session.execute(
                text(_COUNTED_SQL), {**params, "since": since, "daily_cap": MAX_CALLS_PER_PAYER_PER_DAY}
            )
        ).all()
        firsts = {
            (row.merchant_id, row.slug): row.first_ts for row in (await session.execute(text(_FIRST_SQL), params)).all()
        }
        sellers: dict[uuid.UUID, _Tally] = defaultdict(_Tally)
        endpoints: dict[tuple[uuid.UUID, str], _Tally] = defaultdict(_Tally)
        for row in counted:
            sellers[row.merchant_id].add(row.payer, row.calls, row.successes)
            endpoints[(row.merchant_id, row.slug)].add(row.payer, row.calls, row.successes)
        seller_first: dict[uuid.UUID, datetime] = {}
        for (merchant_id, _slug), first in firsts.items():
            if merchant_id not in seller_first or first < seller_first[merchant_id]:
                seller_first[merchant_id] = first

        def tenure(first: datetime | None) -> int:
            return 0 if first is None else max(0, (moment - first).days)

        rows: list[SellerReputation] = []
        for merchant_id, tally in sellers.items():
            result = compute_reputation(
                ReputationStats(
                    counted_calls=tally.calls,
                    successes=tally.successes,
                    distinct_payers=tally.distinct,
                    tenure_days=tenure(seller_first.get(merchant_id)),
                )
            )
            rows.append(_row(merchant_id, None, result, moment))
        for (merchant_id, slug), tally in endpoints.items():
            result = compute_reputation(
                ReputationStats(
                    counted_calls=tally.calls,
                    successes=tally.successes,
                    distinct_payers=tally.distinct,
                    tenure_days=tenure(firsts.get((merchant_id, slug))),
                )
            )
            rows.append(_row(merchant_id, slug, result, moment))
        await _store_reputation(session, rows)
        await session.commit()
    return len(rows)


async def _store_reputation(session: AsyncSession, rows: list[SellerReputation]) -> None:
    """Upsert the current snapshot and remove sellers and endpoints that are no longer in it."""
    current = {(row.seller_id, row.endpoint_slug) for row in rows}
    existing = (
        await session.execute(select(SellerReputation.id, SellerReputation.seller_id, SellerReputation.endpoint_slug))
    ).all()
    stale = [row.id for row in existing if (row.seller_id, row.endpoint_slug) not in current]
    for start in range(0, len(stale), 500):
        await session.execute(delete(SellerReputation).where(SellerReputation.id.in_(stale[start : start + 500])))

    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    for seller_level in (True, False):
        group = [row for row in rows if (row.endpoint_slug is None) == seller_level]
        statement = insert(SellerReputation)
        changes = {name: statement.excluded[name] for name in _UPDATE_FIELDS}
        if seller_level:
            upsert = statement.on_conflict_do_update(
                index_elements=["seller_id"], index_where=text("endpoint_slug IS NULL"), set_=changes
            )
        else:
            upsert = statement.on_conflict_do_update(index_elements=["seller_id", "endpoint_slug"], set_=changes)
        for start in range(0, len(group), 500):
            values = [
                {
                    "id": uuid.uuid4(),
                    "seller_id": row.seller_id,
                    "endpoint_slug": row.endpoint_slug,
                    "score": row.score,
                    "success_rate": row.success_rate,
                    "counted_calls_30d": row.counted_calls_30d,
                    "distinct_payers_30d": row.distinct_payers_30d,
                    "tenure_days": row.tenure_days,
                    "updated_at": row.updated_at,
                }
                for row in group[start : start + 500]
            ]
            await session.execute(upsert.values(values))


def _row(merchant_id: uuid.UUID, slug: str | None, result: ReputationResult, moment: datetime) -> SellerReputation:
    return SellerReputation(
        seller_id=merchant_id,
        endpoint_slug=slug,
        score=result.score,
        success_rate=result.success_rate,
        counted_calls_30d=result.counted_calls,
        distinct_payers_30d=result.distinct_payers,
        tenure_days=result.tenure_days,
        updated_at=moment,
    )


async def load_reputation(
    session: AsyncSession,
) -> tuple[dict[uuid.UUID, SellerReputation], dict[str, SellerReputation]]:
    """Seller-level rows by merchant id and endpoint-level rows by slug."""
    rows = (await session.execute(select(SellerReputation))).scalars().all()
    by_seller = {row.seller_id: row for row in rows if row.endpoint_slug is None}
    by_slug = {row.endpoint_slug: row for row in rows if row.endpoint_slug is not None}
    return by_seller, by_slug


class ReputationJob:
    """Background task started by the app lifespan; recomputes every `reputation_interval_seconds`."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self._maker = maker
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="kasgate-reputation")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.info("reputation job stopped")
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await recompute_reputation(self._maker)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("reputation recompute failed")
            await asyncio.sleep(get_settings().reputation_interval_seconds)
