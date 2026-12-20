"""GateKeeper v2 Phase 1 (GK-2.1): scoped TTL agent session keys (fail-closed)."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from gatekeeper.policy import MAX_SOMPI, RouteRejected, canonical_origin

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


class SessionKeyStore:
    """In-memory session key registry with atomic cumulative-spend reservations under an asyncio.Lock."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.time
        self._keys: dict[str, SessionKey] = {}
        self._reservations: dict[str, str] = {}
        self.lock = asyncio.Lock()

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
            for reservation_id in list(key.reservations):
                self._reservations.pop(reservation_id, None)
            key.reservations.clear()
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

    def reserve_locked(self, session_key_id: str, reservation_id: str, amount_sompi: int) -> None:
        key = self._keys[session_key_id]
        key.reservations[reservation_id] = amount_sompi
        self._reservations[reservation_id] = session_key_id

    def commit_locked(self, reservation_id: str) -> None:
        session_key_id = self._reservations.pop(reservation_id, None)
        if session_key_id is None:
            return
        key = self._keys[session_key_id]
        key.spent_sompi += key.reservations.pop(reservation_id, 0)

    def release_locked(self, reservation_id: str) -> None:
        session_key_id = self._reservations.pop(reservation_id, None)
        if session_key_id is not None:
            self._keys[session_key_id].reservations.pop(reservation_id, None)

    def has_reservation_locked(self, reservation_id: str) -> bool:
        return reservation_id in self._reservations
