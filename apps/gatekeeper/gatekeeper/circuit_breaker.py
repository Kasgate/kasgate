"""GateKeeper v2 Phase 2 (GK-2.2): manual kill switches and automated circuit breakers (fail-closed)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from gatekeeper.policy import RouteRejected, canonical_origin
from gatekeeper.v2_store import SQLiteDatabase

Scope = Literal["global", "agent", "session_key"]
SCOPES: tuple[str, ...] = ("global", "agent", "session_key")
BreakerKind = Literal["consecutive_5xx", "denial_burst", "price_spike_streak", "dispute_audit_failed"]
BREAKER_KINDS: tuple[str, ...] = ("consecutive_5xx", "denial_burst", "price_spike_streak", "dispute_audit_failed")


class KillSwitchError(ValueError):
    """Raised for malformed kill-switch / circuit-breaker requests."""


@dataclass(frozen=True)
class Freeze:
    scope: str
    target_id: str | None
    reason: str
    frozen_at: float

    def to_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "target_id": self.target_id, "reason": self.reason, "frozen_at": self.frozen_at}


ORIGIN_BREAKER_KINDS: tuple[str, ...] = ("consecutive_5xx", "price_spike_streak", "dispute_audit_failed")
AGENT_BREAKER_KINDS: tuple[str, ...] = ("denial_burst",)

#: Scope each automated breaker is keyed by when the offending request identifies one.
BREAKER_SCOPES: dict[str, str] = {
    "consecutive_5xx": "origin",
    "denial_burst": "agent",
    "price_spike_streak": "origin",
    "dispute_audit_failed": "origin",
}
BREAKER_RESET_SCOPES: tuple[str, ...] = ("global", "origin", "agent")


def breaker_scope(kind: str, target: str | None) -> str:
    """Return global for an untargeted trip, otherwise the scope (origin / agent) the kind is keyed by."""
    return "global" if not target else BREAKER_SCOPES.get(kind, "origin")


@dataclass(frozen=True)
class BreakerTrip:
    kind: str
    target: str | None
    tripped_at: float
    detail: str

    @property
    def scope(self) -> str:
        return breaker_scope(self.kind, self.target)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "scope": self.scope,
            "target": self.target,
            "tripped_at": self.tripped_at,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class BreakerConfig:
    """Automated circuit-breaker thresholds. A threshold of None disables that breaker."""

    max_consecutive_5xx: int | None = None
    denial_burst_threshold: int | None = None
    denial_burst_window_sec: float = 60.0
    price_spike_streak_threshold: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_consecutive_5xx", "denial_burst_threshold", "price_spike_streak_threshold"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise KillSwitchError(f"{name} must be a positive integer or null")
        if not self.denial_burst_window_sec > 0:
            raise KillSwitchError("denial_burst_window_sec must be positive")


def validate_scope(scope: object, target_id: object) -> tuple[str, str]:
    if scope not in SCOPES:
        raise KillSwitchError("scope must be one of global, agent, session_key")
    if scope == "global":
        if target_id not in (None, ""):
            raise KillSwitchError("global scope takes no target_id")
        return "global", ""
    if not isinstance(target_id, str) or not target_id or target_id != target_id.strip() or len(target_id) > 128:
        raise KillSwitchError("target_id is required for agent and session_key scopes")
    return str(scope), target_id


class KillSwitchRegistry:
    """Manual freezes (persisted to SQLite when configured) plus in-process automated breaker state."""

    def __init__(
        self,
        *,
        db: SQLiteDatabase | None = None,
        config: BreakerConfig | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db = db
        self.config = config or BreakerConfig()
        self.clock = clock or time.time
        self._freezes: dict[tuple[str, str], Freeze] = {}
        self._trips: dict[tuple[str, str], BreakerTrip] = {}
        self._5xx: dict[str, int] = {}
        self._spikes: dict[str, int] = {}
        self._denials: dict[str, deque[float]] = {}
        if db is not None:
            for row in db.execute("SELECT scope, target_id, reason, frozen_at FROM kill_switches"):
                key = (str(row["scope"]), str(row["target_id"]))
                self._freezes[key] = Freeze(key[0], key[1] or None, str(row["reason"]), float(row["frozen_at"]))

    # -- manual kill switches ------------------------------------------------------------------------------------------

    def freeze(self, scope: object, target_id: object = None, reason: object = "manual_freeze") -> Freeze:
        sc, tid = validate_scope(scope, target_id)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 256:
            raise KillSwitchError("reason must be a non-empty string of at most 256 characters")
        freeze = Freeze(sc, tid or None, reason, float(self.clock()))
        if self.db is not None:
            self.db.transaction(
                [
                    (
                        "INSERT INTO kill_switches (scope, target_id, reason, frozen_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(scope, target_id) DO UPDATE SET reason = excluded.reason, "
                        "frozen_at = excluded.frozen_at",
                        (sc, tid, reason, freeze.frozen_at),
                    )
                ]
            )
        self._freezes[(sc, tid)] = freeze
        return freeze

    def unfreeze(self, scope: object, target_id: object = None) -> bool:
        sc, tid = validate_scope(scope, target_id)
        if self.db is not None:
            self.db.transaction([("DELETE FROM kill_switches WHERE scope = ? AND target_id = ?", (sc, tid))])
        return self._freezes.pop((sc, tid), None) is not None

    def check_frozen(self, agent_id: str | None, session_key_id: str | None) -> Freeze | None:
        """Return the freeze blocking this request, if any. Raises on store failure (caller fails closed)."""
        if self.db is not None:
            # Re-read so freezes written by another process sharing the DB take effect immediately.
            rows = self.db.execute("SELECT scope, target_id, reason, frozen_at FROM kill_switches")
            self._freezes = {
                (str(r["scope"]), str(r["target_id"])): Freeze(
                    str(r["scope"]), str(r["target_id"]) or None, str(r["reason"]), float(r["frozen_at"])
                )
                for r in rows
            }
        if ("global", "") in self._freezes:
            return self._freezes[("global", "")]
        if agent_id is not None and ("agent", agent_id) in self._freezes:
            return self._freezes[("agent", agent_id)]
        if session_key_id is not None and ("session_key", session_key_id) in self._freezes:
            return self._freezes[("session_key", session_key_id)]
        return None

    # -- automated circuit breakers ------------------------------------------------------------------------------------

    def _trip(self, kind: str, target: str | None, detail: str) -> BreakerTrip | None:
        key = (kind, target or "")
        if key in self._trips:
            return None
        trip = BreakerTrip(kind, target, float(self.clock()), detail)
        self._trips[key] = trip
        return trip

    def check_open(self, agent_id: str | None, origin: str | None) -> BreakerTrip | None:
        """Return the open breaker blocking this request, if any.

        A request that does not identify its origin (or agent) cannot prove it is unrelated to an open
        origin-scoped (or agent-scoped) breaker, so it fails closed while any such breaker is open.
        """
        for kind in BREAKER_KINDS:
            trip = self._trips.get((kind, ""))
            if trip is not None:
                return trip
        if origin is None or not origin.strip():
            trip = self._any_scoped(ORIGIN_BREAKER_KINDS)
            if trip is not None:
                return trip
        else:
            for kind in ORIGIN_BREAKER_KINDS:
                trip = self._trips.get((kind, origin))
                if trip is not None:
                    return trip
        if agent_id is None or not agent_id.strip():
            trip = self._any_scoped(AGENT_BREAKER_KINDS)
            if trip is not None:
                return trip
        else:
            for kind in AGENT_BREAKER_KINDS:
                trip = self._trips.get((kind, agent_id))
                if trip is not None:
                    return trip
        return None

    def _any_scoped(self, kinds: tuple[str, ...]) -> BreakerTrip | None:
        for (kind, target), trip in self._trips.items():
            if target and kind in kinds:
                return trip
        return None

    def trip_origin_dispute(self, origin: str, dispute_id: str) -> BreakerTrip | None:
        """Phase 3: pause spend to the given origin after a failed escrow response audit (dispute trigger)."""
        return self._trip("dispute_audit_failed", origin, f"dispute_audit_failed:{dispute_id}")

    def report_upstream_outcome(self, origin: str | None, status_code: int) -> list[BreakerTrip]:
        """Record an upstream HTTP status after payment.

        Trips the consecutive-5xx breaker scoped to the offending origin; falls back to the global breaker only
        when the origin is unknown, so one failing origin never freezes spend to unrelated origins.
        """
        threshold = self.config.max_consecutive_5xx
        if threshold is None:
            return []
        trips: list[BreakerTrip] = []
        for target in [origin if origin else ""]:
            if status_code >= 500:
                self._5xx[target] = self._5xx.get(target, 0) + 1
                if self._5xx[target] >= threshold:
                    trip = self._trip("consecutive_5xx", target or None, f"{self._5xx[target]} consecutive 5xx")
                    if trip is not None:
                        trips.append(trip)
            else:
                self._5xx[target] = 0
        return trips

    def record_denial(self, agent_id: str | None, origin: str | None, reason: str) -> list[BreakerTrip]:
        """Record a policy denial.

        The denial-burst breaker is scoped to the offending agent (global only when the agent is unknown) and the
        price-spike streak breaker to the offending origin (global only when the origin is unknown).
        """
        trips: list[BreakerTrip] = []
        now = float(self.clock())
        burst = self.config.denial_burst_threshold
        if burst is not None:
            for target in [agent_id if agent_id else ""]:
                window = self._denials.setdefault(target, deque())
                window.append(now)
                while window and window[0] <= now - self.config.denial_burst_window_sec:
                    window.popleft()
                if len(window) >= burst:
                    trip = self._trip("denial_burst", target or None, f"{len(window)} denials in window")
                    if trip is not None:
                        trips.append(trip)
        spike = self.config.price_spike_streak_threshold
        if spike is not None:
            for target in [origin if origin else ""]:
                if reason == "quote_deviation_exceeded":
                    self._spikes[target] = self._spikes.get(target, 0) + 1
                    if self._spikes[target] >= spike:
                        trip = self._trip("price_spike_streak", target or None, f"{self._spikes[target]} spikes")
                        if trip is not None:
                            trips.append(trip)
                else:
                    self._spikes[target] = 0
        return trips

    def record_allow(self, origin: str | None) -> None:
        if self.config.price_spike_streak_threshold is not None:
            self._spikes[origin if origin else ""] = 0

    def reset(self, kind: object = None, target: object = None, scope: object = None) -> int:
        """Reset auto-tripped breakers: all (kind None), one kind, one (kind, target), or by scope.

        scope narrows the reset to global trips, origin-scoped trips or agent-scoped trips; combine it with
        target to reset one origin or agent. Origin targets are matched after canonical origin normalization
        (exact string when the target is not a valid origin). Returns count reset.
        """
        if kind is not None and kind not in BREAKER_KINDS:
            raise KillSwitchError("kind must be consecutive_5xx, denial_burst or price_spike_streak")
        if target is not None and (not isinstance(target, str) or len(target) > 512):
            raise KillSwitchError("target is invalid")
        if scope is not None and scope not in BREAKER_RESET_SCOPES:
            raise KillSwitchError("scope must be one of global, origin, agent")
        origin_target: object = target
        if isinstance(target, str) and scope in (None, "origin"):
            try:
                origin_target = canonical_origin(target)
            except RouteRejected:
                origin_target = target
        removed = 0
        for key in list(self._trips):
            if kind is not None and key[0] != kind:
                continue
            key_scope = breaker_scope(key[0], key[1] or None)
            if scope is not None and key_scope != scope:
                continue
            if target is not None:
                wanted = origin_target if key_scope == "origin" and scope in (None, "origin") else target
                if key[1] != wanted:
                    continue
            del self._trips[key]
            removed += 1
            if key[0] == "consecutive_5xx":
                self._5xx.pop(key[1], None)
            elif key[0] == "price_spike_streak":
                self._spikes.pop(key[1], None)
            else:
                self._denials.pop(key[1], None)
        return removed

    def status(self) -> dict[str, Any]:
        trips = [t.to_dict() for t in self._trips.values()]
        return {
            "freezes": [f.to_dict() for f in self._freezes.values()],
            "tripped_breakers": trips,
            "scoped_breakers": {scope: [t for t in trips if t["scope"] == scope] for scope in BREAKER_RESET_SCOPES},
            "config": {
                "max_consecutive_5xx": self.config.max_consecutive_5xx,
                "denial_burst_threshold": self.config.denial_burst_threshold,
                "denial_burst_window_sec": self.config.denial_burst_window_sec,
                "price_spike_streak_threshold": self.config.price_spike_streak_threshold,
            },
        }
