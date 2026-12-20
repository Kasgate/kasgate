"""GateKeeper v2 Phase 1 (GK-2.1): scoped TTL agent session keys (fail-closed)."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from gatekeeper.policy import MAX_SOMPI, RouteRejected, canonical_origin
from gatekeeper.v2_store import SQLiteSessionKeyStore, StoredSessionKey

MAX_SESSION_TTL_SEC = 30 * 86_400
_ID_MAX = 128


class SessionKeyError(ValueError):
    """Raised when a session key cannot be issued with the given parameters."""


@dataclass
class SessionKey:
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

    @property
    def reserved_sompi(self) -> int:
        return sum(self.reservations.values())

    def public_dict(self) -> dict[str, object]:
        return {
            "session_key_id": self.session_key_id,
            "policy_hash": self.policy_hash,
            "agent_id": self.agent_id,
            "expires_at": self.expires_at,
            "max_cumulative_sompi": self.max_cumulative_sompi,
            "spent_sompi": self.spent_sompi,
            "reserved_sompi": self.reserved_sompi,
            "allowed_origins": list(self.allowed_origins),
            "allowed_merchants": list(self.allowed_merchants),
            "revoked": self.revoked,
            "created_at": self.created_at,
        }


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= _ID_MAX and value == value.strip()


def _stored(key: SessionKey) -> StoredSessionKey:
    return StoredSessionKey(
        session_key_id=key.session_key_id,
        policy_hash=key.policy_hash,
        agent_id=key.agent_id,
        expires_at=key.expires_at,
        max_cumulative_sompi=key.max_cumulative_sompi,
        spent_sompi=key.spent_sompi,
        allowed_origins=key.allowed_origins,
        allowed_merchants=key.allowed_merchants,
        revoked=key.revoked,
        created_at=key.created_at,
    )


class SessionKeyStore:
    """Session key registry with atomic cumulative-spend reservations under an asyncio.Lock.

    In-memory by default; when backed by a SQLiteSessionKeyStore, keys, spent amounts, revocation state and open
    reservations are persisted and reloaded on construction (survive process restarts).

    Reservation accounting after revocation is deterministic: revoking a key drops its held reservations (so they no
    longer count as reserved) but remembers them, so a later commit of such a reservation still adds its amount to
    the revoked key's spent_sompi; a later release discards it without changing spent_sompi.
    """

    def __init__(
        self, clock: Callable[[], float] | None = None, *, backend: SQLiteSessionKeyStore | None = None
    ) -> None:
        self._clock = clock or time.time
        self._backend = backend
        self._keys: dict[str, SessionKey] = {}
        # reservation_id -> (session_key_id, amount_sompi); kept after revocation until commit/release.
        self._reservations: dict[str, tuple[str, int]] = {}
        self.lock = asyncio.Lock()
        if backend is not None:
            stored, reservations = backend.load()
            for sid, sk in stored.items():
                self._keys[sid] = SessionKey(
                    session_key_id=sk.session_key_id,
                    policy_hash=sk.policy_hash,
                    agent_id=sk.agent_id,
                    expires_at=sk.expires_at,
                    max_cumulative_sompi=sk.max_cumulative_sompi,
                    spent_sompi=sk.spent_sompi,
                    allowed_origins=sk.allowed_origins,
                    allowed_merchants=sk.allowed_merchants,
                    revoked=sk.revoked,
                    created_at=sk.created_at,
                    reservations=dict(sk.reservations),
                )
            held_amounts = {rid: amt for sk in stored.values() for rid, amt in sk.reservations.items()}
            for rid, kid in reservations.items():
                amount = held_amounts.get(rid)
                if amount is None:
                    amount = backend.reservation_amount(rid) or 0
                self._reservations[rid] = (kid, amount)

    def now(self) -> float:
        return float(self._clock())

    # -- issuance / listing / revocation -------------------------------------------------------------------------------

    async def issue(
        self,
        *,
        policy_hash: str,
        agent_id: str,
        ttl_seconds: int,
        max_cumulative_sompi: int,
        allowed_origins: Iterable[str] = (),
        allowed_merchants: Iterable[str] = (),
    ) -> SessionKey:
        if not _valid_id(agent_id):
            raise SessionKeyError("agent_id is invalid")
        if not isinstance(policy_hash, str) or not policy_hash.startswith("sha256:"):
            raise SessionKeyError("policy_hash is invalid")
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, int)
            or not 1 <= ttl_seconds <= MAX_SESSION_TTL_SEC
        ):
            raise SessionKeyError("ttl_seconds is out of range")
        if (
            isinstance(max_cumulative_sompi, bool)
            or not isinstance(max_cumulative_sompi, int)
            or not 0 <= max_cumulative_sompi <= MAX_SOMPI
        ):
            raise SessionKeyError("max_cumulative_sompi is invalid")
        origins: list[str] = []
        for origin in allowed_origins:
            try:
                origins.append(canonical_origin(origin))
            except RouteRejected as exc:
                raise SessionKeyError("allowed_origins contains a malformed origin") from exc
        merchants = list(allowed_merchants)
        if not all(_valid_id(m) for m in merchants):
            raise SessionKeyError("allowed_merchants contains an invalid merchant id")
        async with self.lock:
            now = self.now()
            key = SessionKey(
                session_key_id="gsk_" + secrets.token_hex(16),
                policy_hash=policy_hash,
                agent_id=agent_id,
                expires_at=now + ttl_seconds,
                max_cumulative_sompi=max_cumulative_sompi,
                allowed_origins=tuple(sorted(set(origins))),
                allowed_merchants=tuple(sorted(set(merchants))),
                created_at=now,
            )
            if self._backend is not None:
                self._backend.save_key(_stored(key))
            self._keys[key.session_key_id] = key
            return key

    async def list_keys(self) -> list[SessionKey]:
        async with self.lock:
            return list(self._keys.values())

    async def get(self, session_key_id: str) -> SessionKey | None:
        async with self.lock:
            return self._keys.get(session_key_id)

    async def revoke(self, session_key_id: str) -> SessionKey | None:
        """Immediately revoke a session key and drop its outstanding reservations. None if unknown."""
        async with self.lock:
            key = self._keys.get(session_key_id)
            if key is None:
                return None
            key.revoked = True
            key.reservations.clear()  # open reservations stay remembered in self._reservations for later commits
            if self._backend is not None:
                self._backend.revoke(_stored(key))
            return key

    # -- validation and spend (caller must hold `self.lock`) --------------------------------------------------------

    def check_locked(
        self,
        session_key_id: object,
        *,
        policy_hash: str,
        origin: str | None,
        merchant_id: str | None,
        amount_sompi: int,
    ) -> str | None:
        """Return a denial reason, or None when the key may spend `amount_sompi` now."""
        if not isinstance(session_key_id, str):
            return "session_key_unknown"
        key = self._keys.get(session_key_id)
        if key is None:
            return "session_key_unknown"
        if key.revoked:
            return "session_key_revoked"
        if self.now() >= key.expires_at:
            return "session_key_expired"
        if key.policy_hash != policy_hash:
            return "session_key_policy_mismatch"
        if key.allowed_origins and (origin is None or origin not in key.allowed_origins):
            return "session_key_origin_not_allowed"
        if key.allowed_merchants and (merchant_id is None or merchant_id not in key.allowed_merchants):
            return "session_key_merchant_not_allowed"
        if key.spent_sompi + key.reserved_sompi + amount_sompi > key.max_cumulative_sompi:
            return "session_key_budget_exceeded"
        return None

    def record_locked(self, session_key_id: object) -> SessionKey | None:
        """Return the session key record (caller holds the store lock), or None if unknown."""
        if not isinstance(session_key_id, str):
            return None
        return self._keys.get(session_key_id)

    def agent_id_locked(self, session_key_id: object) -> str | None:
        if not isinstance(session_key_id, str):
            return None
        key = self._keys.get(session_key_id)
        return None if key is None else key.agent_id

    def reserve_locked(self, session_key_id: str, reservation_id: str, amount_sompi: int) -> None:
        key = self._keys[session_key_id]
        if self._backend is not None:
            self._backend.save_reservation(_stored(key), reservation_id, amount_sompi)
        key.reservations[reservation_id] = amount_sompi
        self._reservations[reservation_id] = (session_key_id, amount_sompi)

    def commit_locked(self, reservation_id: str) -> None:
        mapped = self._reservations.get(reservation_id)
        if mapped is None:
            return
        session_key_id, amount = mapped
        key = self._keys[session_key_id]
        if self._backend is not None:
            persisted = _stored(key)
            persisted.spent_sompi += amount
            self._backend.finish_reservation(persisted, reservation_id)
        self._reservations.pop(reservation_id, None)
        key.reservations.pop(reservation_id, None)
        key.spent_sompi += amount

    def release_locked(self, reservation_id: str) -> None:
        mapped = self._reservations.get(reservation_id)
        if mapped is None:
            return
        key = self._keys[mapped[0]]
        if self._backend is not None:
            self._backend.finish_reservation(_stored(key), reservation_id)
        self._reservations.pop(reservation_id, None)
        key.reservations.pop(reservation_id, None)

    def has_reservation_locked(self, reservation_id: str) -> bool:
        return reservation_id in self._reservations
