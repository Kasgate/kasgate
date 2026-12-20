"""GateKeeper v2 Phase 2/3: optional SQLite durability for v2 spend, session keys, receipts, kill switches,
escrows and disputes."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from gatekeeper.policy_engine import LedgerEntry


class LedgerError(RuntimeError):
    """Raised by a v2 state backend (spend ledger, session keys, receipts, kill switches) when it cannot persist."""


V2_DB_PATH_ENV = "GATEKEEPER_V2_DB_PATH"
_BUSY_TIMEOUT_MS = 5_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spend_ledger (
    reservation_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    amount_sompi INTEGER NOT NULL,
    amount_micro_usd INTEGER,
    session_key_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('reserved', 'committed', 'released'))
);
CREATE INDEX IF NOT EXISTS spend_ledger_ts ON spend_ledger (ts);
CREATE TABLE IF NOT EXISTS session_keys (
    session_key_id TEXT PRIMARY KEY,
    policy_hash TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    max_cumulative_sompi INTEGER NOT NULL,
    spent_sompi INTEGER NOT NULL DEFAULT 0,
    allowed_origins TEXT NOT NULL DEFAULT '[]',
    allowed_merchants TEXT NOT NULL DEFAULT '[]',
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS session_reservations (
    reservation_id TEXT PRIMARY KEY,
    session_key_id TEXT NOT NULL,
    amount_sompi INTEGER NOT NULL,
    held INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS audit_receipts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL UNIQUE,
    decision_timestamp REAL NOT NULL,
    agent_id TEXT,
    session_key_id TEXT,
    decision TEXT NOT NULL,
    reservation_id TEXT,
    body TEXT NOT NULL,
    txid TEXT,
    zk_receipt_id TEXT,
    settled_at REAL
);
CREATE INDEX IF NOT EXISTS audit_receipts_reservation ON audit_receipts (reservation_id);
CREATE TABLE IF NOT EXISTS kill_switches (
    scope TEXT NOT NULL CHECK (scope IN ('global', 'agent', 'session_key')),
    target_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL,
    frozen_at REAL NOT NULL,
    PRIMARY KEY (scope, target_id)
);
CREATE TABLE IF NOT EXISTS escrow_records (
    escrow_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('locked', 'released', 'disputed', 'refunded')),
    agent_id TEXT,
    origin TEXT,
    created_at REAL NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS escrow_records_state ON escrow_records (state);
CREATE TABLE IF NOT EXISTS dispute_bundles (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    dispute_id TEXT NOT NULL UNIQUE,
    escrow_id TEXT NOT NULL UNIQUE,
    origin TEXT,
    created_at REAL NOT NULL,
    body TEXT NOT NULL
);
"""


class StoreError(LedgerError):
    """Raised when the SQLite v2 store cannot be opened, read or written (callers fail closed)."""


def v2_db_path_from_env(environ: dict[str, str] | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    raw = env.get(V2_DB_PATH_ENV)
    if raw is None or raw.strip() == "":
        return None
    if raw != raw.strip():
        raise StoreError("GATEKEEPER_V2_DB_PATH must not contain surrounding whitespace")
    return Path(raw)


@dataclass
class StoredSessionKey:
    """Plain row representation exchanged between the SQLite store and SessionKeyStore."""

    session_key_id: str
    policy_hash: str
    agent_id: str
    expires_at: float
    max_cumulative_sompi: int
    spent_sompi: int = 0
    allowed_origins: tuple[str, ...] = ()
    allowed_merchants: tuple[str, ...] = ()
    revoked: bool = False
    created_at: float = 0.0
    reservations: dict[str, int] = field(default_factory=dict)


class SQLiteDatabase:
    """One WAL-mode SQLite connection shared by the v2 stores. Every failure raises StoreError (fail closed)."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = str(path)
        self.lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._open()

    def _open(self) -> None:
        try:
            parent = Path(self.path).parent
            if self.path != ":memory:":
                parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path, timeout=_BUSY_TIMEOUT_MS / 1000, check_same_thread=False, isolation_level=None
            )
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.executescript(_SCHEMA)
        except (sqlite3.Error, OSError) as exc:
            raise StoreError("v2 store unavailable") from exc
        self._conn = conn

    def execute(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            if self._conn is None:
                raise StoreError("v2 store unavailable")
            try:
                return list(self._conn.execute(sql, tuple(params)).fetchall())
            except sqlite3.Error as exc:
                raise StoreError("v2 store unavailable") from exc

    def transaction(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        """Run statements atomically (BEGIN IMMEDIATE .. COMMIT); any failure rolls back and raises StoreError."""
        with self.lock:
            if self._conn is None:
                raise StoreError("v2 store unavailable")
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                for sql, params in statements:
                    conn.execute(sql, params)
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    self._conn = None
                raise StoreError("v2 store unavailable") from exc

    def close(self) -> None:
        with self.lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None


class SQLiteSpendLedger:
    """SpendLedger backend persisting reservations/commits/releases across restarts."""

    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    @staticmethod
    def _entry(row: sqlite3.Row) -> LedgerEntry:
        from gatekeeper.policy_engine import LedgerEntry

        return LedgerEntry(
            reservation_id=str(row["reservation_id"]),
            ts=float(row["ts"]),
            amount_sompi=int(row["amount_sompi"]),
            amount_micro_usd=None if row["amount_micro_usd"] is None else int(row["amount_micro_usd"]),
            session_key_id=None if row["session_key_id"] is None else str(row["session_key_id"]),
            status=row["status"],
        )

    def entries_since(self, since: float) -> list[LedgerEntry]:
        rows = self.db.execute(
            "SELECT * FROM spend_ledger WHERE ts > ? AND status != 'released'",
            (since,),
        )
        return [self._entry(r) for r in rows]

    def get(self, reservation_id: str) -> LedgerEntry | None:
        rows = self.db.execute("SELECT * FROM spend_ledger WHERE reservation_id = ?", (reservation_id,))
        return self._entry(rows[0]) if rows else None

    def put(self, entry: LedgerEntry) -> None:
        self.db.transaction(
            [
                (
                    "INSERT INTO spend_ledger (reservation_id, ts, amount_sompi, amount_micro_usd, session_key_id, "
                    "status) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(reservation_id) DO UPDATE SET ts = excluded.ts, "
                    "amount_sompi = excluded.amount_sompi, amount_micro_usd = excluded.amount_micro_usd, "
                    "session_key_id = excluded.session_key_id, status = excluded.status",
                    (
                        entry.reservation_id,
                        float(entry.ts),
                        int(entry.amount_sompi),
                        entry.amount_micro_usd,
                        entry.session_key_id,
                        entry.status,
                    ),
                )
            ]
        )


class SQLiteSessionKeyStore:
    """Persistence for session keys and their open reservations (including reservations kept after revocation)."""

    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    def load(self) -> tuple[dict[str, StoredSessionKey], dict[str, str]]:
        keys: dict[str, StoredSessionKey] = {}
        for row in self.db.execute("SELECT * FROM session_keys ORDER BY created_at, session_key_id"):
            key = StoredSessionKey(
                session_key_id=str(row["session_key_id"]),
                policy_hash=str(row["policy_hash"]),
                agent_id=str(row["agent_id"]),
                expires_at=float(row["expires_at"]),
                max_cumulative_sompi=int(row["max_cumulative_sompi"]),
                spent_sompi=int(row["spent_sompi"]),
                allowed_origins=tuple(json.loads(row["allowed_origins"])),
                allowed_merchants=tuple(json.loads(row["allowed_merchants"])),
                revoked=bool(row["revoked"]),
                created_at=float(row["created_at"]),
            )
            keys[key.session_key_id] = key
        reservations: dict[str, str] = {}
        for row in self.db.execute("SELECT * FROM session_reservations"):
            rid, kid, amount = str(row["reservation_id"]), str(row["session_key_id"]), int(row["amount_sompi"])
            reservations[rid] = kid
            if row["held"] and kid in keys:
                keys[kid].reservations[rid] = amount
        return keys, reservations

    @staticmethod
    def _key_upsert(key: StoredSessionKey) -> tuple[str, tuple[Any, ...]]:
        return (
            "INSERT INTO session_keys (session_key_id, policy_hash, agent_id, expires_at, max_cumulative_sompi, "
            "spent_sompi, allowed_origins, allowed_merchants, revoked, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_key_id) DO UPDATE SET spent_sompi = excluded.spent_sompi, revoked = excluded.revoked",
            (
                key.session_key_id,
                key.policy_hash,
                key.agent_id,
                key.expires_at,
                key.max_cumulative_sompi,
                key.spent_sompi,
                json.dumps(list(key.allowed_origins)),
                json.dumps(list(key.allowed_merchants)),
                1 if key.revoked else 0,
                key.created_at,
            ),
        )

    def save_key(self, key: StoredSessionKey) -> None:
        self.db.transaction([self._key_upsert(key)])

    def save_reservation(
        self, key: StoredSessionKey, reservation_id: str, amount_sompi: int, *, held: bool = True
    ) -> None:
        self.db.transaction(
            [
                self._key_upsert(key),
                (
                    "INSERT INTO session_reservations (reservation_id, session_key_id, amount_sompi, held) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(reservation_id) DO UPDATE SET held = excluded.held",
                    (reservation_id, key.session_key_id, amount_sompi, 1 if held else 0),
                ),
            ]
        )

    def revoke(self, key: StoredSessionKey) -> None:
        self.db.transaction(
            [
                self._key_upsert(key),
                ("UPDATE session_reservations SET held = 0 WHERE session_key_id = ?", (key.session_key_id,)),
            ]
        )

    def finish_reservation(self, key: StoredSessionKey, reservation_id: str) -> None:
        self.db.transaction(
            [
                self._key_upsert(key),
                ("DELETE FROM session_reservations WHERE reservation_id = ?", (reservation_id,)),
            ]
        )

    def reservation_amount(self, reservation_id: str) -> int | None:
        rows = self.db.execute(
            "SELECT amount_sompi FROM session_reservations WHERE reservation_id = ?", (reservation_id,)
        )
        return int(rows[0]["amount_sompi"]) if rows else None


class SQLiteEscrowStore:
    """Persistence for Phase 3 escrow records and signed dispute bundles (atomic, fail-closed via StoreError)."""

    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    def load_escrows(self) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT body FROM escrow_records ORDER BY created_at, escrow_id")
        return [json.loads(r["body"]) for r in rows]

    def load_disputes(self) -> list[dict[str, Any]]:
        return [json.loads(r["body"]) for r in self.db.execute("SELECT body FROM dispute_bundles ORDER BY seq")]

    @staticmethod
    def _escrow_upsert(record: Mapping[str, Any]) -> tuple[str, tuple[Any, ...]]:
        return (
            "INSERT INTO escrow_records (escrow_id, state, agent_id, origin, created_at, body) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(escrow_id) DO UPDATE "
            "SET state = excluded.state, body = excluded.body",
            (
                record["escrow_id"],
                record["state"],
                record.get("agent_id"),
                record.get("origin"),
                float(record["created_at"]),
                json.dumps(record, sort_keys=True, separators=(",", ":")),
            ),
        )

    def save_escrow(self, record: Mapping[str, Any]) -> None:
        self.db.transaction([self._escrow_upsert(record)])

    def save_dispute(self, record: Mapping[str, Any], bundle: Mapping[str, Any]) -> None:
        """Atomically persist a disputed escrow record together with its evidence bundle."""
        self.db.transaction(
            [
                self._escrow_upsert(record),
                (
                    "INSERT INTO dispute_bundles (dispute_id, escrow_id, origin, created_at, body) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        bundle["dispute_id"],
                        bundle["escrow_id"],
                        bundle.get("origin"),
                        float(bundle["created_at"]),
                        json.dumps(bundle, sort_keys=True, separators=(",", ":")),
                    ),
                ),
            ]
        )
