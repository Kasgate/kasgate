"""GateKeeper v2 Phase 1 (GK-2.1): multi-window velocity limits, allow/deny lists, deviation guardrails."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from gatekeeper.policy import (
    MAX_SOMPI,
    GateKeeperPolicy,
    RouteRejected,
    canonical_origin,
    normalize_route,
    usd_to_micro,
)
from gatekeeper.session_keys import SessionKeyStore

SOMPI_PER_KAS = 100_000_000
WINDOW_SECONDS: dict[str, int] = {"hourly": 3600, "daily": 86_400, "monthly": 2_592_000}
MAX_WINDOW_SECONDS = max(WINDOW_SECONDS.values())

ReservationStatus = Literal["reserved", "committed", "released"]


class LedgerError(RuntimeError):
    """Raised by a spend ledger backend when it cannot persist or read state."""


class ReservationNotFoundError(LookupError):
    """Raised when committing or releasing an unknown (or already finalised) reservation."""


@dataclass
class LedgerEntry:
    reservation_id: str
    ts: float
    amount_sompi: int
    amount_micro_usd: int | None
    session_key_id: str | None = None
    status: ReservationStatus = "reserved"


class SpendLedger(Protocol):
    """Storage for timestamped policy spend entries. Any exception raised is treated as an outage (fail closed)."""

    def entries_since(self, since: float) -> list[LedgerEntry]: ...

    def get(self, reservation_id: str) -> LedgerEntry | None: ...

    def put(self, entry: LedgerEntry) -> None: ...


class InMemorySpendLedger:
    """Default ledger backend keeping entries in process memory."""

    def __init__(self) -> None:
        self._entries: dict[str, LedgerEntry] = {}

    def entries_since(self, since: float) -> list[LedgerEntry]:
        return [e for e in self._entries.values() if e.ts > since and e.status != "released"]

    def get(self, reservation_id: str) -> LedgerEntry | None:
        return self._entries.get(reservation_id)

    def put(self, entry: LedgerEntry) -> None:
        self._entries[entry.reservation_id] = entry


class PolicyDecision(BaseModel):
    """Structured, deterministic result of one policy evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reason: str
    policy_hash: str | None
    details: dict[str, Any] = Field(default_factory=dict)
    reservation_id: str | None = None
    amount_sompi: int | None = None
    amount_micro_usd: int | None = None


@dataclass
class EvaluationRequest:
    amount_sompi: Any
    origin: Any = None
    path: Any = "/"
    merchant_id: Any = None
    challenge_recipient: Any = None
    expected_recipient: Any = None
    catalog_baseline_sompi: Any = None
    expected_sompi: Any = None
    expected_usd: Any = None
    kas_usd_price: Any = None
    quoted_at: Any = None
    session_key_id: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


def _is_sompi(value: object, *, allow_zero: bool = True) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return (0 if allow_zero else 1) <= value <= MAX_SOMPI


def _to_epoch(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        result = float(value)
    elif isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        result = value.timestamp()
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        result = parsed.timestamp()
    else:
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _to_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None or isinstance(value, float):
        return None
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int | str):
        try:
            result = Decimal(value)
        except InvalidOperation:
            return None
    else:
        return None
    if not result.is_finite():
        return None
    return result


def sompi_to_micro_usd(amount_sompi: int, kas_usd_price: Decimal) -> int:
    """Ceil-convert sompi to micro-USD at the quoted KAS/USD price (conservative, exact Decimal math)."""
    micro = Decimal(amount_sompi) * kas_usd_price * Decimal(1_000_000) / Decimal(SOMPI_PER_KAS)
    integral = int(micro)
    return integral + 1 if micro > integral else integral


def exceeds_deviation(amount: int, baseline: int, max_bps: int) -> bool:
    """True when `amount` is above `baseline` by more than `max_bps` basis points (exact integer math)."""
    if amount <= baseline:
        return False
    if baseline == 0:
        return True
    return (amount - baseline) * 10_000 > max_bps * baseline


class PolicyEngine:
    """Fail-closed GateKeeper v2 policy engine with atomic check-and-reserve under one asyncio.Lock."""

    def __init__(
        self,
        policy: GateKeeperPolicy,
        *,
        ledger: SpendLedger | None = None,
        session_keys: SessionKeyStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.policy = policy
        self.policy_hash = policy.policy_hash
        self.ledger: SpendLedger = ledger if ledger is not None else InMemorySpendLedger()
        self.clock = clock or time.time
        self.session_keys = session_keys if session_keys is not None else SessionKeyStore(clock=self.clock)
        self._lock = asyncio.Lock()

    def _deny(self, reason: str, **details: Any) -> PolicyDecision:
        return PolicyDecision(allowed=False, reason=reason, policy_hash=self.policy_hash, details=details)

    # -- pure checks ---------------------------------------------------------------------------------------------------

    def _check_target(self, req: EvaluationRequest) -> tuple[str | None, PolicyDecision | None, str | None, str | None]:
        origin: str | None = None
        if req.origin is not None:
            try:
                origin = canonical_origin(req.origin)
            except RouteRejected:
                return None, self._deny("invalid_origin"), None, None
        try:
            route = normalize_route(req.path if req.path is not None else "/")
        except RouteRejected:
            return None, self._deny("invalid_route"), origin, None
        merchant = req.merchant_id
        if merchant is not None and (not isinstance(merchant, str) or merchant == "" or merchant != merchant.strip()):
            return None, self._deny("invalid_merchant_id"), origin, route
        policy = self.policy
        for rule in policy.denylist:
            if rule.matches(merchant, origin, route):
                return None, self._deny("denylisted", origin=origin, route=route, merchant_id=merchant), origin, route
        if policy.allowlist_only and not any(rule.matches(merchant, origin, route) for rule in policy.allowlist):
            return None, self._deny("not_allowlisted", origin=origin, route=route, merchant_id=merchant), origin, route
        return route, None, origin, route

    def _check_recipient_and_deviation(self, req: EvaluationRequest, amount: int) -> PolicyDecision | None:
        if req.expected_recipient is not None:
            expected = req.expected_recipient
            actual = req.challenge_recipient
            if (
                not isinstance(expected, str)
                or not isinstance(actual, str)
                or expected == ""
                or actual.strip().lower() != expected.strip().lower()
            ):
                return self._deny("recipient_mismatch")
        bps = self.policy.max_deviation_bps
        for name in ("catalog_baseline_sompi", "expected_sompi"):
            baseline = getattr(req, name)
            if baseline is None:
                continue
            if not _is_sompi(baseline):
                return self._deny("invalid_baseline", field=name)
            if bps is None:
                if amount > baseline:
                    return self._deny("quote_deviation_exceeded", field=name, baseline_sompi=baseline)
            elif exceeds_deviation(amount, baseline, bps):
                return self._deny(
                    "quote_deviation_exceeded", field=name, baseline_sompi=baseline, max_deviation_bps=bps
                )
        return None

    def _resolve_quote(self, req: EvaluationRequest, now: float) -> tuple[Decimal | None, PolicyDecision | None]:
        price = _to_decimal(req.kas_usd_price)
        quoted_at = _to_epoch(req.quoted_at)
        if price is None or price <= 0 or quoted_at is None:
            return None, self._deny("stale_or_missing_quote")
        age = now - quoted_at
        if age > self.policy.max_quote_age_sec or age < -self.policy.max_quote_age_sec:
            return None, self._deny("stale_or_missing_quote", quote_age_sec=round(age, 3))
        return price, None

    # -- evaluation ----------------------------------------------------------------------------------------------------

    async def evaluate(self, req: EvaluationRequest, *, reserve: bool = False) -> PolicyDecision:
        try:
            async with self._lock:
                return self._evaluate_locked(req, reserve=reserve)
        except Exception:  # noqa: BLE001 - any unexpected failure must fail closed
            return self._deny("policy_evaluation_error")

    def _evaluate_locked(self, req: EvaluationRequest, *, reserve: bool) -> PolicyDecision:
        policy = self.policy
        now = float(self.clock())
        amount = req.amount_sompi
        if not _is_sompi(amount, allow_zero=False):
            return self._deny("invalid_amount")

        _, denial, origin, route = self._check_target(req)
        if denial is not None:
            return denial
        denial = self._check_recipient_and_deviation(req, amount)
        if denial is not None:
            return denial

        if policy.max_per_call_sompi is not None and amount > policy.max_per_call_sompi:
            return self._deny("per_call_sompi_exceeded", max_per_call_sompi=policy.max_per_call_sompi)

        usd_needed = policy.usd_caps_active or req.expected_usd is not None
        micro: int | None = None
        if usd_needed:
            price, denial = self._resolve_quote(req, now)
            if denial is not None or price is None:
                return denial or self._deny("stale_or_missing_quote")
            micro = sompi_to_micro_usd(amount, price)
            per_call_usd = policy.usd_cap_micro("max_per_call_usd")
            if per_call_usd is not None and micro > per_call_usd:
                return self._deny("per_call_usd_exceeded", amount_micro_usd=micro, max_per_call_usd_micro=per_call_usd)
            if req.expected_usd is not None:
                expected_usd = _to_decimal(req.expected_usd)
                if expected_usd is None or expected_usd < 0:
                    return self._deny("invalid_expected_usd")
                try:
                    expected_micro = usd_to_micro(expected_usd)
                except ValueError:
                    return self._deny("invalid_expected_usd")
                bps = policy.max_deviation_bps
                if bps is None:
                    if micro > expected_micro:
                        return self._deny("quote_deviation_exceeded", field="expected_usd")
                elif exceeds_deviation(micro, expected_micro, bps):
                    return self._deny("quote_deviation_exceeded", field="expected_usd", max_deviation_bps=bps)

        # Ledger windows (reserved + committed count against every rolling window).
        try:
            entries = self.ledger.entries_since(now - MAX_WINDOW_SECONDS)
        except Exception:  # noqa: BLE001 - ledger outage fails closed
            return self._deny("ledger_unavailable")
        for window, seconds in WINDOW_SECONDS.items():
            sompi_cap = getattr(policy, f"max_{window}_sompi")
            usd_cap = policy.usd_cap_micro(f"max_{window}_usd")
            if sompi_cap is None and usd_cap is None:
                continue
            in_window = [e for e in entries if e.ts > now - seconds and e.status != "released"]
            if sompi_cap is not None:
                used = sum(e.amount_sompi for e in in_window)
                if used + amount > sompi_cap:
                    return self._deny(f"{window}_sompi_exceeded", used_sompi=used, cap_sompi=sompi_cap)
            if usd_cap is not None and micro is not None:
                if any(e.amount_micro_usd is None for e in in_window):
                    return self._deny("ledger_unavailable")
                used_usd = sum(e.amount_micro_usd or 0 for e in in_window)
                if used_usd + micro > usd_cap:
                    return self._deny(f"{window}_usd_exceeded", used_micro_usd=used_usd, cap_micro_usd=usd_cap)

        session_key_id: str | None = None
        if req.session_key_id is not None:
            reason = self.session_keys.check_locked(
                req.session_key_id,
                policy_hash=self.policy_hash,
                origin=origin,
                merchant_id=req.merchant_id,
                amount_sompi=amount,
            )
            if reason is not None:
                return self._deny(reason)
            session_key_id = str(req.session_key_id)

        if not reserve:
            return PolicyDecision(
                allowed=True,
                reason="allowed",
                policy_hash=self.policy_hash,
                details={"origin": origin, "route": route, "dry_run": True},
                amount_sompi=amount,
                amount_micro_usd=micro,
            )

        reservation_id = uuid.uuid4().hex
        entry = LedgerEntry(reservation_id, now, amount, micro, session_key_id, "reserved")
        try:
            self.ledger.put(entry)
        except Exception:  # noqa: BLE001
            return self._deny("ledger_unavailable")
        if session_key_id is not None:
            self.session_keys.reserve_locked(session_key_id, reservation_id, amount)
        return PolicyDecision(
            allowed=True,
            reason="reserved",
            policy_hash=self.policy_hash,
            details={"origin": origin, "route": route},
            reservation_id=reservation_id,
            amount_sompi=amount,
            amount_micro_usd=micro,
        )

    async def _transition(self, reservation_id: str, target: Literal["committed", "released"]) -> LedgerEntry:
        async with self._lock:
            try:
                entry = self.ledger.get(reservation_id)
            except Exception as exc:
                raise LedgerError("ledger unavailable") from exc
            if entry is None or entry.status != "reserved":
                raise ReservationNotFoundError(reservation_id)
            entry.status = target
            try:
                self.ledger.put(entry)
            except Exception as exc:
                entry.status = "reserved"
                raise LedgerError("ledger unavailable") from exc
            if target == "committed":
                self.session_keys.commit_locked(reservation_id)
            else:
                self.session_keys.release_locked(reservation_id)
            return entry

    async def commit(self, reservation_id: str) -> LedgerEntry:
        return await self._transition(reservation_id, "committed")

    async def release(self, reservation_id: str) -> LedgerEntry:
        return await self._transition(reservation_id, "released")
