"""Persistent atomic spend guard backed by SQLite in `GATEKEEPER_DATA_DIR`."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from gatekeeper.config import (
    DEFAULT_MAX_DAILY_SOMPI,
    DEFAULT_MAX_PER_CALL_SOMPI,
    MAX_SQLITE_INT,
    ConfigError,
    GateKeeperSettings,
    validate_tx_id,
)

NonNegativeInt = Annotated[int, Field(ge=0, le=MAX_SQLITE_INT)]
PositiveInt = Annotated[int, Field(gt=0, le=MAX_SQLITE_INT)]

LEDGER_DB_FILENAME = "spend_ledger.sqlite3"
MAX_MEMO_LENGTH = 256
_SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_CONNECT_TIMEOUT_SECONDS = _SQLITE_BUSY_TIMEOUT_MS / 1000.0


class SpendGuardError(RuntimeError):
    """Base error for spend guard failures."""


class SpendCapExceededError(SpendGuardError):
    """Fail-closed error raised when a payment would exceed per-call or daily spend caps."""


class ReservationNotFoundError(SpendGuardError):
    """Raised when committing or releasing an unknown reservation ID."""


class SpendStateError(SpendGuardError):
    """Raised on an invalid reservation state transition."""


class SpendReservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    reservation_id: str
    utc_day: str
    amount_sompi: NonNegativeInt
    status: Literal["reserved", "committed", "released"]
    tx_id: str | None = None
    memo: str = ""
    created_at: datetime
    updated_at: datetime


class SpendSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    today_spent_sompi: NonNegativeInt
    remaining_daily_sompi: NonNegativeInt
    max_per_call_sompi: PositiveInt
    max_daily_sompi: PositiveInt
    calls_today: NonNegativeInt


def _utc_day(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%d")


def _check_positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > MAX_SQLITE_INT:
        raise ValueError(f"{name} must be an integer between 1 and {MAX_SQLITE_INT}")
    return value


def _check_non_negative_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_SQLITE_INT:
        raise ValueError(f"{name} must be an integer between 0 and {MAX_SQLITE_INT}")
    return value


def _check_memo(memo: str) -> str:
    if not isinstance(memo, str):
        raise ValueError("memo must be a string")
    if len(memo) > MAX_MEMO_LENGTH:
        raise ValueError(f"memo cannot exceed {MAX_MEMO_LENGTH} characters")
    return memo


def _chmod_best_effort(path: Path, mode: int) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


class SpendGuard:
    """Atomic, restart-persistent per-call and per-UTC-day spend cap enforcer.

    Uses SQLite in WAL mode with `BEGIN IMMEDIATE` write transactions and a process-local
    reentrant lock so concurrent reservations from asyncio tasks, threads, or processes
    cannot race past `max_daily_sompi`.

    Daily accounting uses fixed UTC calendar days (`YYYY-MM-DD`). Spend resets at
    00:00:00 UTC, so a burst straddling UTC midnight can spend up to `max_daily_sompi`
    before midnight and up to `max_daily_sompi` after midnight. Time is always sourced
    from the constructor-injected `clock` (default `datetime.now(UTC)`), never from
    per-call caller input.
    """

    def __init__(
        self,
        data_dir: Path | str,
        *,
        max_per_call_sompi: int = DEFAULT_MAX_PER_CALL_SOMPI,
        max_daily_sompi: int = DEFAULT_MAX_DAILY_SOMPI,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if (
            isinstance(max_per_call_sompi, bool)
            or not isinstance(max_per_call_sompi, int)
            or max_per_call_sompi <= 0
            or max_per_call_sompi > MAX_SQLITE_INT
        ):
            raise ConfigError(f"max_per_call_sompi must be an integer between 1 and {MAX_SQLITE_INT}")
        if (
            isinstance(max_daily_sompi, bool)
            or not isinstance(max_daily_sompi, int)
            or max_daily_sompi <= 0
            or max_daily_sompi > MAX_SQLITE_INT
        ):
            raise ConfigError(f"max_daily_sompi must be an integer between 1 and {MAX_SQLITE_INT}")
        if max_per_call_sompi > max_daily_sompi:
            raise ConfigError("max_per_call_sompi cannot exceed max_daily_sompi")

        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        _chmod_best_effort(self._data_dir, 0o700)
        self._db_path = self._data_dir / LEDGER_DB_FILENAME
        self._max_per_call_sompi = max_per_call_sompi
        self._max_daily_sompi = max_daily_sompi
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._init_db()

    @classmethod
    def from_settings(
        cls,
        settings: GateKeeperSettings,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> SpendGuard:
        return cls(
            data_dir=settings.gatekeeper_data_dir,
            max_per_call_sompi=settings.max_per_call_sompi,
            max_daily_sompi=settings.max_daily_sompi,
            clock=clock,
        )

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def max_per_call_sompi(self) -> int:
        return self._max_per_call_sompi

    @property
    def max_daily_sompi(self) -> int:
        return self._max_daily_sompi

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path,
            timeout=_SQLITE_CONNECT_TIMEOUT_SECONDS,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        return conn

    def _init_db(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS spend_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    utc_day TEXT NOT NULL,
                    amount_sompi INTEGER NOT NULL CHECK (amount_sompi >= 0),
                    status TEXT NOT NULL CHECK (status IN ('reserved', 'committed', 'released')),
                    tx_id TEXT NULL,
                    memo TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_spend_reservations_day_status
                ON spend_reservations (utc_day, status)
                """
            )
        _chmod_best_effort(self._db_path, 0o600)

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> SpendReservation:
        return SpendReservation(
            reservation_id=str(row["reservation_id"]),
            utc_day=str(row["utc_day"]),
            amount_sompi=int(row["amount_sompi"]),
            status=row["status"],
            tx_id=row["tx_id"],
            memo=str(row["memo"]),
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )

    def reserve(
        self,
        amount_sompi: int,
        *,
        memo: str = "",
    ) -> SpendReservation:
        """Atomically reserve `amount_sompi` against per-call and UTC-day caps.

        Raises `SpendCapExceededError` (fail-closed) if the reservation would breach either cap.
        """
        amount = _check_positive_int(amount_sompi, "amount_sompi")
        checked_memo = _check_memo(memo)
        if amount > self._max_per_call_sompi:
            raise SpendCapExceededError(
                f"requested {amount} sompi exceeds per-call cap of {self._max_per_call_sompi} sompi"
            )

        ts = self._clock().astimezone(UTC)
        day = _utc_day(ts)
        ts_iso = ts.isoformat()
        reservation_id = uuid.uuid4().hex

        with self._lock, contextlib.closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(amount_sompi), 0) AS total
                    FROM spend_reservations
                    WHERE utc_day = ? AND status IN ('reserved', 'committed')
                    """,
                    (day,),
                ).fetchone()
                used_today = int(row["total"]) if row is not None else 0
                if used_today + amount > self._max_daily_sompi:
                    conn.execute("ROLLBACK")
                    remaining = max(0, self._max_daily_sompi - used_today)
                    raise SpendCapExceededError(
                        f"requested {amount} sompi exceeds remaining daily cap of {remaining} sompi "
                        f"(used {used_today}/{self._max_daily_sompi} on {day} UTC)"
                    )

                conn.execute(
                    """
                    INSERT INTO spend_reservations (
                        reservation_id, utc_day, amount_sompi, status, tx_id, memo, created_at, updated_at
                    ) VALUES (?, ?, ?, 'reserved', NULL, ?, ?, ?)
                    """,
                    (reservation_id, day, amount, checked_memo, ts_iso, ts_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return SpendReservation(
            reservation_id=reservation_id,
            utc_day=day,
            amount_sompi=amount,
            status="reserved",
            tx_id=None,
            memo=checked_memo,
            created_at=ts,
            updated_at=ts,
        )

    def commit(
        self,
        reservation_id: str,
        *,
        actual_sompi: int | None = None,
        tx_id: str | None = None,
    ) -> SpendReservation:
        """Atomically commit a reservation once payment is executed.

        If `actual_sompi` is omitted, commits the reserved amount. If `actual_sompi` exceeds
        either the per-call cap or the remaining daily cap, the transaction rolls back
        fail-closed with `SpendCapExceededError` and leaves the reservation in `reserved`
        state so the caller can release or reconcile it explicitly.
        """
        validated_tx_id = validate_tx_id(tx_id) if tx_id is not None else None
        actual = _check_non_negative_int(actual_sompi, "actual_sompi") if actual_sompi is not None else None
        ts = self._clock().astimezone(UTC)
        ts_iso = ts.isoformat()

        with self._lock, contextlib.closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM spend_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if existing is None:
                    conn.execute("ROLLBACK")
                    raise ReservationNotFoundError(f"unknown reservation '{reservation_id}'")

                status = str(existing["status"])
                reserved_amount = int(existing["amount_sompi"])
                day = str(existing["utc_day"])

                if status == "released":
                    conn.execute("ROLLBACK")
                    raise SpendStateError(f"reservation '{reservation_id}' was already released")
                if status == "committed":
                    conn.execute("ROLLBACK")
                    if actual is not None and actual != reserved_amount:
                        raise SpendStateError(
                            f"reservation '{reservation_id}' already committed with {reserved_amount} sompi"
                        )
                    existing_tx_id = existing["tx_id"]
                    if validated_tx_id is not None and existing_tx_id != validated_tx_id:
                        raise SpendStateError(
                            f"reservation '{reservation_id}' already committed with a different tx_id"
                        )
                    return self._row_to_reservation(existing)

                final_amount = reserved_amount if actual is None else actual
                if final_amount > self._max_per_call_sompi:
                    conn.execute("ROLLBACK")
                    raise SpendCapExceededError(
                        f"actual spend {final_amount} sompi exceeds per-call cap of {self._max_per_call_sompi} sompi"
                    )

                if final_amount > reserved_amount:
                    delta = final_amount - reserved_amount
                    row = conn.execute(
                        """
                        SELECT COALESCE(SUM(amount_sompi), 0) AS total
                        FROM spend_reservations
                        WHERE utc_day = ? AND status IN ('reserved', 'committed')
                        """,
                        (day,),
                    ).fetchone()
                    used_today = int(row["total"]) if row is not None else 0
                    if used_today + delta > self._max_daily_sompi:
                        conn.execute("ROLLBACK")
                        raise SpendCapExceededError(
                            f"actual spend {final_amount} sompi exceeds daily cap of {self._max_daily_sompi} sompi"
                        )

                conn.execute(
                    """
                    UPDATE spend_reservations
                    SET status = 'committed', amount_sompi = ?, tx_id = ?, updated_at = ?
                    WHERE reservation_id = ?
                    """,
                    (final_amount, validated_tx_id, ts_iso, reservation_id),
                )
                updated = conn.execute(
                    "SELECT * FROM spend_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                conn.execute("COMMIT")
                if updated is None:
                    raise SpendGuardError("committed reservation missing after update")
                return self._row_to_reservation(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def release(self, reservation_id: str) -> None:
        """Release an uncommitted reservation, returning its sompi to the daily budget."""
        ts_iso = self._clock().astimezone(UTC).isoformat()

        with self._lock, contextlib.closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT status FROM spend_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if existing is None:
                    conn.execute("ROLLBACK")
                    raise ReservationNotFoundError(f"unknown reservation '{reservation_id}'")

                status = str(existing["status"])
                if status == "committed":
                    conn.execute("ROLLBACK")
                    raise SpendStateError(f"cannot release committed reservation '{reservation_id}'")
                if status == "released":
                    conn.execute("ROLLBACK")
                    return

                conn.execute(
                    """
                    UPDATE spend_reservations
                    SET status = 'released', updated_at = ?
                    WHERE reservation_id = ?
                    """,
                    (ts_iso, reservation_id),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def get_spend_summary(self) -> SpendSummary:
        """Return today's UTC spend summary (committed + active reserved)."""
        day = _utc_day(self._clock().astimezone(UTC))
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(amount_sompi), 0) AS total_sompi,
                    COUNT(*) AS call_count
                FROM spend_reservations
                WHERE utc_day = ? AND status IN ('reserved', 'committed')
                """,
                (day,),
            ).fetchone()

        spent = int(row["total_sompi"]) if row is not None else 0
        calls = int(row["call_count"]) if row is not None else 0
        remaining = max(0, self._max_daily_sompi - spent)
        return SpendSummary(
            today_spent_sompi=spent,
            remaining_daily_sompi=remaining,
            max_per_call_sompi=self._max_per_call_sompi,
            max_daily_sompi=self._max_daily_sompi,
            calls_today=calls,
        )
