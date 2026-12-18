"""Background swap poller (Wave 4C): drives every in-flight stablecoin settlement to its end state.

Each tick (``poll_once``):

1. Unpaid settlements whose fixed-rate quote expired are marked ``expired`` (they release their Beta cap volume).
2. Paid settlements still in flight (``confirming`` / ``exchanging`` / ``sending`` with a bound ``buyer_kas_txid``) are
   synced, oldest ``updated_at`` first, at most once per tick (batch size x 20 per tick), through EXACTLY the logic of
   ``POST /v1/pay/stablecoin/settlements/{id}/sync`` (``app.pay_routes.reconcile_stablecoin_settlement``): provider
   status binding, destination-chain verification of the payout hash, the unique payout-hash savepoint,
   ``mark_order_stablecoin_settled``, Receipt v2 and ``pay.stablecoin_settled``.

Every settlement is isolated: a provider outage or any error on one row is logged and counted, and the tick moves on.
The loop itself never dies on an error (it logs and sleeps). Configuration (environment, ``app/config.py`` is owned
elsewhere): ``SWAP_POLLER_ENABLED`` (default: on when stablecoin settlement is active), ``SWAP_POLLER_INTERVAL_SECONDS``
(default 15, 1..3600) and ``SWAP_POLLER_BATCH_SIZE`` (default 50, 1..500; also the expiry batch).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.models import Merchant, StablecoinSettlement
from app.swap.destination import env_flag, env_int, env_text
from app.swap.types import TERMINAL_STATUSES, SwapError, SwapOrderStatus

logger = logging.getLogger("kasgate.swap.poller")

IN_FLIGHT_STATUSES: Final[tuple[str, ...]] = (
    SwapOrderStatus.CONFIRMING.value,
    SwapOrderStatus.EXCHANGING.value,
    SwapOrderStatus.SENDING.value,
)
AWAITING_DEPOSIT_STATUSES: Final[tuple[str, ...]] = (
    SwapOrderStatus.CREATED.value,
    SwapOrderStatus.WAITING.value,
)
UNPAID_POLL_GRACE_SECONDS: Final = 300
DEFAULT_INTERVAL_SECONDS: Final = 15.0
DEFAULT_BATCH_SIZE: Final = 50
MAX_BATCHES_PER_TICK: Final = 20


class SwapPollerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    enabled: bool
    interval_seconds: float = Field(default=DEFAULT_INTERVAL_SECONDS, ge=1.0, le=3600.0)
    batch_size: int = Field(default=DEFAULT_BATCH_SIZE, ge=1, le=500)


def poller_config(settings: Settings, environ: Mapping[str, str] | None = None) -> SwapPollerConfig:
    """The poller configuration from the environment; a malformed value refuses to start (ValueError)."""
    env = os.environ if environ is None else environ
    raw_interval = env_text(env, "SWAP_POLLER_INTERVAL_SECONDS")
    try:
        interval = DEFAULT_INTERVAL_SECONDS if raw_interval is None else float(raw_interval)
    except ValueError:
        raise ValueError("SWAP_POLLER_INTERVAL_SECONDS must be a number of seconds") from None
    return SwapPollerConfig(
        enabled=env_flag(env, "SWAP_POLLER_ENABLED", settings.swap_active) and settings.swap_active,
        interval_seconds=interval,
        batch_size=env_int(env, "SWAP_POLLER_BATCH_SIZE", DEFAULT_BATCH_SIZE),
    )


@dataclass
class PollReport:
    """What one tick did (counts) and which settlements raised (ids, for logs and tests)."""

    polled: int = 0
    finished: int = 0
    failed: int = 0
    in_flight: int = 0
    expired: int = 0
    errors: int = 0
    errored_ids: list[uuid.UUID] = field(default_factory=list)


class SwapPoller:
    """Syncs in-flight stablecoin settlements in the background (start / stop) or one tick at a time (poll_once).

    Collaborators are read from ``state`` (the FastAPI app.state) on every tick, so a router, verifier or Redis client
    swapped on app.state (tests, a reload) is picked up: ``swap_router``, ``destination_verifier`` (resolved like the
    routes do) and ``redis``.
    """

    def __init__(
        self,
        state: Any,
        maker: async_sessionmaker[AsyncSession],
        *,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_batches: int = MAX_BATCHES_PER_TICK,
    ) -> None:
        if interval_seconds <= 0 or batch_size < 1 or max_batches < 1:
            raise ValueError("interval_seconds must be positive; batch_size and max_batches at least 1")
        self._state = state
        self._maker = maker
        self.interval_seconds = interval_seconds
        self.batch_size = batch_size
        self.max_batches = max_batches
        self._task: asyncio.Task[None] | None = None
        self.ticks = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if not self.running:
            self._task = asyncio.create_task(self._run(), name="kasgate-swap-poller")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        while True:
            try:
                report = await self.poll_once()
                if report.errors:
                    logger.warning("swap poller tick: %d of %d settlements errored", report.errors, report.polled)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("swap poller tick failed; retrying after the interval")
            await asyncio.sleep(self.interval_seconds)

    # ------------------------------------------------------------ one tick

    async def poll_once(self, *, now: datetime | None = None) -> PollReport:
        from app.pay_routes import expire_unpaid_settlement

        report = PollReport()
        settings = get_settings()
        if not settings.swap_active:
            return report
        self.ticks += 1
        moment = now or datetime.now(UTC)
        # A snapshot taken once per tick (oldest first, bounded): each settlement is synced at most once per tick.
        # Poll awaiting-deposit settlements BEFORE expiring stale ones so a deposit sent just before quote_expires_at
        # (and already reported by the provider) is auto-bound instead of prematurely expired.
        budget = self.batch_size * self.max_batches
        paid_rows = await self._in_flight(budget)
        remaining = max(0, budget - len(paid_rows))
        awaiting_rows = await self._awaiting_deposit(moment, remaining) if remaining > 0 else []
        keep_open: set[uuid.UUID] = set()
        for settlement_id, merchant_id in paid_rows:
            await self._sync_one(settlement_id, merchant_id, settings, report)
        for settlement_id, merchant_id in awaiting_rows:
            out_status = await self._sync_one(settlement_id, merchant_id, settings, report)
            if out_status in AWAITING_DEPOSIT_STATUSES:
                keep_open.add(settlement_id)
        for settlement_id in await self._stale_unpaid(moment):
            if settlement_id in keep_open:
                continue
            try:
                await expire_unpaid_settlement(self._maker, settlement_id)
                report.expired += 1
            except Exception:
                logger.warning("swap poller could not expire settlement %s", settlement_id, exc_info=True)
        return report

    async def _stale_unpaid(self, now: datetime) -> list[uuid.UUID]:
        terminal = [status.value for status in TERMINAL_STATUSES]
        async with self._maker() as db:
            rows = await db.execute(
                select(StablecoinSettlement.id)
                .where(
                    StablecoinSettlement.buyer_kas_txid.is_(None),
                    StablecoinSettlement.status.not_in(terminal),
                    # Only after the deposit grace window, so a deposit sent just before quote_expires_at can still be
                    # auto-detected even if its sync errored or was squeezed out of this tick's batch budget.
                    StablecoinSettlement.quote_expires_at < now - timedelta(seconds=UNPAID_POLL_GRACE_SECONDS),
                )
                .order_by(StablecoinSettlement.quote_expires_at)
                .limit(self.batch_size)
            )
            return [row[0] for row in rows]

    async def _in_flight(self, limit: int) -> list[tuple[uuid.UUID, uuid.UUID]]:
        model = StablecoinSettlement
        query = (
            select(model.id, model.merchant_id)
            .where(model.status.in_(IN_FLIGHT_STATUSES), model.buyer_kas_txid.is_not(None))
            .order_by(model.updated_at, model.id)
            .limit(limit)
        )
        async with self._maker() as db:
            return [(row[0], row[1]) for row in await db.execute(query)]

    async def _awaiting_deposit(self, now: datetime, limit: int) -> list[tuple[uuid.UUID, uuid.UUID]]:
        model = StablecoinSettlement
        grace_floor = now - timedelta(seconds=UNPAID_POLL_GRACE_SECONDS)
        query = (
            select(model.id, model.merchant_id)
            .where(
                model.status.in_(AWAITING_DEPOSIT_STATUSES),
                model.buyer_kas_txid.is_(None),
                model.quote_expires_at >= grace_floor,
            )
            .order_by(model.updated_at, model.id)
            .limit(limit)
        )
        async with self._maker() as db:
            return [(row[0], row[1]) for row in await db.execute(query)]

    async def _sync_one(
        self, settlement_id: uuid.UUID, merchant_id: uuid.UUID, settings: Settings, report: PollReport
    ) -> str | None:
        from app.pay_routes import (
            StablecoinApiError,
            reconcile_stablecoin_settlement,
            resolve_buyer_verifier,
            resolve_destination_verifier,
            resolve_swap_router,
        )

        report.polled += 1
        try:
            async with self._maker() as db:
                merchant = await db.get(Merchant, merchant_id)
            if merchant is None:
                raise LookupError(f"merchant {merchant_id} of settlement {settlement_id} is gone")
            out = await reconcile_stablecoin_settlement(
                resolve_swap_router(self._state),
                self._maker,
                self._state.redis,
                merchant,
                settlement_id,
                settings,
                resolve_destination_verifier(self._state),
                verifier=resolve_buyer_verifier(self._state),
            )
        except asyncio.CancelledError:
            raise
        except (SwapError, StablecoinApiError) as exc:
            report.errors += 1
            report.errored_ids.append(settlement_id)
            logger.warning("swap poller: settlement %s not synced (%s)", settlement_id, exc)
            return None
        except Exception:
            report.errors += 1
            report.errored_ids.append(settlement_id)
            logger.warning("swap poller: settlement %s raised while syncing", settlement_id, exc_info=True)
            return None
        if out.status == SwapOrderStatus.FINISHED.value:
            report.finished += 1
        elif out.status == SwapOrderStatus.EXPIRED.value:
            report.expired += 1
        elif out.status in IN_FLIGHT_STATUSES or out.status in AWAITING_DEPOSIT_STATUSES:
            report.in_flight += 1
        else:
            report.failed += 1
        return out.status
