"""Reputation- and health-aware KasRelay node routing with session spend caps and allowlists.

Weighs node sync status (Synced preferred, Syncing deprioritized, Down excluded), latency, 24h uptime and
reputation score while strictly enforcing per-call caps, session spend caps (under parallel load) and explicit
node/slug allowlists.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Final

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError, field_validator

from gatekeeper.router import (
    DEFAULT_FAILURE_THRESHOLD,
    DEFAULT_MAX_ATTEMPTS,
    MAX_MEMO_CHARS,
    NETWORK,
    Candidate,
    NodeSyncStatus,
    PaymentMode,
    PaymentNotSentError,
    PaymentSentError,
    PaymentTransport,
    PositiveSompi,
    RouteError,
    RouteRequest,
    RouteResult,
    SpendDeniedError,
    SpendGuardProtocol,
    TransportResponse,
    validate_provider_url,
)

__all__ = [
    "KasRelayRoutingPolicy",
    "KasRelaySessionRouter",
    "candidates_from_manifest",
    "rank_kasrelay_candidates",
    "score_kasrelay_candidate",
]

_STRICT: Final = ConfigDict(extra="forbid", frozen=True, strict=True)
_SYNC_TIER: Final[dict[NodeSyncStatus | None, int]] = {
    "Synced": 0,
    "Unknown": 1,
    None: 1,
    "Syncing": 2,
}
_DEFAULT_REPUTATION: Final = 50.0
_DEFAULT_UPTIME: Final = 0.5
_MAX_LATENCY_BUCKET_MS: Final = 5000.0


class KasRelayRoutingPolicy(BaseModel):
    """Agent routing policy for KasRelay nodes: network, allowlists, health floors and spend caps."""

    model_config = _STRICT

    network: StrictStr = NETWORK
    allowed_nodes: tuple[StrictStr, ...] | None = None
    allowed_slugs: tuple[StrictStr, ...] | None = None
    max_call_sompi: PositiveSompi | None = None
    max_session_sompi: PositiveSompi | None = None
    allow_syncing: StrictBool = True
    min_uptime_24h: Annotated[float, Field(ge=0.0, le=1.0)] = 0.0
    min_reputation_score: Annotated[float, Field(ge=0.0, le=100.0)] = 0.0

    @field_validator("allowed_nodes")
    @classmethod
    def _validate_nodes(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        return tuple(validate_provider_url(url) for url in value)

    @field_validator("min_uptime_24h", "min_reputation_score")
    @classmethod
    def _finite_floor(cls, value: float) -> float:
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("policy threshold must be a finite number")
        return float(value)


def _cheapest_within(candidate: Candidate, cap: int) -> int | None:
    affordable = [candidate.amount_for(mode) for mode in candidate.modes() if candidate.amount_for(mode) <= cap]
    return min(affordable) if affordable else None


def score_kasrelay_candidate(
    candidate: Candidate,
    cheapest_sompi: int,
) -> tuple[int, float, int, int, str]:
    """Deterministic multi-factor ranking key (lower is better).

    Order of precedence:
    1. Sync status tier: Synced (0) < Unknown/None (1) < Syncing (2).
    2. Composite quality penalty weighing reputation (45%), 24h uptime (35%), and latency (20%).
    3. Cheapest usable price in sompi.
    4. Channel availability (0 if available, else 1).
    5. Provider URL (lexicographic tie-break).
    """
    sync_tier = _SYNC_TIER.get(candidate.sync_status, 1)
    reputation = _DEFAULT_REPUTATION if candidate.reputation_score is None else candidate.reputation_score
    uptime = _DEFAULT_UPTIME if candidate.uptime_24h is None else candidate.uptime_24h
    latency_bucket = min(candidate.latency_ms, _MAX_LATENCY_BUCKET_MS) / 50.0  # 0..100 scale
    quality_penalty = round(
        (100.0 - reputation) * 0.45 + (1.0 - uptime) * 100.0 * 0.35 + latency_bucket * 0.20,
        6,
    )
    channel_rank = 0 if candidate.channel_available else 1
    return (sync_tier, quality_penalty, cheapest_sompi, channel_rank, candidate.provider_url)


def rank_kasrelay_candidates(
    candidates: Sequence[Candidate],
    *,
    cap_sompi: int,
    policy: KasRelayRoutingPolicy | None = None,
    session_spent_sompi: int = 0,
) -> list[Candidate]:
    """Filter and rank KasRelay candidates by health, reputation, latency, uptime, allowlists and spend caps."""
    if cap_sompi <= 0:
        return []
    effective_policy = policy or KasRelayRoutingPolicy()
    effective_cap = cap_sompi
    if effective_policy.max_call_sompi is not None:
        effective_cap = min(effective_cap, effective_policy.max_call_sompi)
    if effective_policy.max_session_sompi is not None:
        remaining = effective_policy.max_session_sompi - session_spent_sompi
        if remaining <= 0:
            return []
        effective_cap = min(effective_cap, remaining)

    allowed_nodes = None if effective_policy.allowed_nodes is None else set(effective_policy.allowed_nodes)
    allowed_slugs = None if effective_policy.allowed_slugs is None else set(effective_policy.allowed_slugs)

    scored: list[tuple[tuple[int, float, int, int, str], Candidate]] = []
    for candidate in candidates:
        if candidate.network != effective_policy.network:
            continue
        if not candidate.healthy or candidate.sync_status == "Down":
            continue
        if not effective_policy.allow_syncing and candidate.sync_status == "Syncing":
            continue
        if allowed_nodes is not None and candidate.provider_url not in allowed_nodes:
            continue
        if allowed_slugs is not None and candidate.slug not in allowed_slugs:
            continue
        if effective_policy.min_uptime_24h > 0.0 and (candidate.uptime_24h or 0.0) < effective_policy.min_uptime_24h:
            continue
        if (
            effective_policy.min_reputation_score > 0.0
            and (candidate.reputation_score or 0.0) < effective_policy.min_reputation_score
        ):
            continue
        cheapest = _cheapest_within(candidate, effective_cap)
        if cheapest is None:
            continue
        scored.append((score_kasrelay_candidate(candidate, cheapest), candidate))

    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored]


def _manifest_number(value: Any) -> float | None:
    """A finite int/float that is not a bool, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def candidates_from_manifest(manifest: Mapping[str, Any]) -> list[Candidate]:
    """Convert a /.well-known/kasrelay.json manifest dictionary into GateKeeper Candidate entries.

    Malformed node entries are skipped one by one, so a single bad entry never discards the whole manifest.
    """
    network = str(manifest.get("network") or NETWORK)
    raw_nodes = manifest.get("nodes")
    if not isinstance(raw_nodes, list):
        return []
    out: list[Candidate] = []
    for node in raw_nodes:
        if not isinstance(node, Mapping):
            continue
        proxy_url = node.get("proxy_url")
        price_sompi = node.get("price_sompi")
        if not isinstance(proxy_url, str) or isinstance(price_sompi, bool) or not isinstance(price_sompi, int):
            continue
        if price_sompi <= 0:
            continue
        raw_modes = node.get("payment_modes")
        if raw_modes is None:
            modes: set[str] = set()
        elif isinstance(raw_modes, (list, tuple)) and all(isinstance(mode, str) for mode in raw_modes):
            modes = set(raw_modes)
        else:
            continue
        raw_health = node.get("health")
        health: Mapping[str, Any] = raw_health if isinstance(raw_health, Mapping) else {}
        status = health.get("status")
        sync_status: NodeSyncStatus = status if status in ("Synced", "Syncing", "Down", "Unknown") else "Unknown"
        latency = _manifest_number(health.get("latency_ms"))
        latency_ms = latency if latency is not None and latency >= 0 else 500.0
        uptime_24h = _manifest_number(health.get("uptime_24h"))
        raw_rep = node.get("reputation")
        rep_block: Mapping[str, Any] = raw_rep if isinstance(raw_rep, Mapping) else {}
        rep_score = _manifest_number(rep_block.get("score"))
        channel_price = node.get("channel_price_sompi")
        channel_price_ok = isinstance(channel_price, int) and not isinstance(channel_price, bool) and channel_price > 0
        slug = node.get("slug")
        try:
            candidate = Candidate(
                provider_url=proxy_url,
                kind="kasrelay_node",
                network=network,
                healthy=sync_status != "Down",
                price_sompi=price_sompi,
                channel_price_sompi=channel_price if channel_price_ok else None,
                latency_ms=latency_ms,
                channel_available="channel_voucher" in modes,
                prepaid_available="prepaid" in modes,
                on_chain_available="on_chain" in modes,
                slug=slug if isinstance(slug, str) else None,
                sync_status=sync_status,
                uptime_24h=uptime_24h,
                reputation_score=rep_score,
            )
        except (ValidationError, ValueError, TypeError):
            continue
        out.append(candidate)
    return out


def _parse_data(response: TransportResponse) -> Any:
    if "json" in response.content_type.lower():
        try:
            return json.loads(response.body)
        except ValueError:
            pass
    return response.body.decode("utf-8", errors="replace")


class KasRelaySessionRouter:
    """Reputation- and health-aware KasRelay router with concurrency-safe session spend cap enforcement."""

    def __init__(
        self,
        spend_guard: SpendGuardProtocol,
        transport: PaymentTransport,
        *,
        max_spend_per_call_sompi: int,
        policy: KasRelayRoutingPolicy | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if not isinstance(spend_guard, SpendGuardProtocol):
            raise TypeError("spend_guard must implement SpendGuardProtocol")
        if not isinstance(transport, PaymentTransport):
            raise TypeError("transport must implement PaymentTransport")
        if isinstance(max_spend_per_call_sompi, bool) or max_spend_per_call_sompi <= 0:
            raise ValueError("max_spend_per_call_sompi must be a positive integer")
        self._guard = spend_guard
        self._transport = transport
        self._cap = max_spend_per_call_sompi
        self._policy = policy or KasRelayRoutingPolicy()
        self._max_attempts = max_attempts
        self._failure_threshold = failure_threshold
        self._clock = clock
        self._failures = 0
        self._session_lock = asyncio.Lock()
        self._session_committed_sompi = 0
        self._session_reserved_sompi = 0

    @property
    def policy(self) -> KasRelayRoutingPolicy:
        return self._policy

    @property
    def session_committed_sompi(self) -> int:
        return self._session_committed_sompi

    @property
    def session_reserved_sompi(self) -> int:
        return self._session_reserved_sompi

    @property
    def session_total_sompi(self) -> int:
        return self._session_committed_sompi + self._session_reserved_sompi

    @property
    def circuit_open(self) -> bool:
        return self._failures >= self._failure_threshold

    def reset_circuit(self) -> None:
        self._failures = 0

    def effective_cap(self, request: RouteRequest) -> int:
        cap = self._cap
        if self._policy.max_call_sompi is not None:
            cap = min(cap, self._policy.max_call_sompi)
        if request.max_spend_sompi is not None:
            cap = min(cap, request.max_spend_sompi)
        return cap

    async def route(self, request: RouteRequest, candidates: Sequence[Candidate]) -> RouteResult:
        if not candidates:
            raise RouteError("no_candidates", "no KasRelay candidates were supplied")
        if self.circuit_open:
            raise SpendDeniedError("circuit_open", "too many paid calls failed in a row; reset the circuit first")

        cap = self.effective_cap(request)
        async with self._session_lock:
            current_session_spend = self._session_committed_sompi + self._session_reserved_sompi

        if self._policy.max_session_sompi is not None and current_session_spend >= self._policy.max_session_sompi:
            raise SpendDeniedError(
                "session_cap_exceeded",
                f"session spend {current_session_spend} has reached max_session_sompi {self._policy.max_session_sompi}",
            )

        ranked = rank_kasrelay_candidates(
            candidates,
            cap_sompi=cap,
            policy=self._policy,
            session_spent_sompi=current_session_spend,
        )
        if not ranked:
            raise RouteError(
                "no_eligible_candidates",
                "no KasRelay candidate satisfies network, health, reputation, allowlist and spend constraints",
            )

        attempts = 0
        for candidate in ranked:
            for mode in candidate.modes():
                amount = candidate.amount_for(mode)
                if amount > cap:
                    continue
                if attempts >= self._max_attempts:
                    raise RouteError("attempts_exhausted", f"stopped after {attempts} attempts")
                attempts += 1
                result = await self._attempt(request, candidate, mode, amount, cap)
                if result is not None:
                    return result
        raise RouteError("all_attempts_failed", "no KasRelay candidate accepted a payment")

    async def _attempt(
        self,
        request: RouteRequest,
        candidate: Candidate,
        mode: PaymentMode,
        amount: int,
        cap: int,
    ) -> RouteResult | None:
        if self.circuit_open:
            raise SpendDeniedError("circuit_open", "too many paid calls failed in a row; reset the circuit first")
        if amount > cap:
            raise SpendDeniedError("over_cap", f"{amount} sompi exceeds per-call cap {cap}")

        memo = f"{request.purpose} {mode} {candidate.provider_url}"[:MAX_MEMO_CHARS]
        async with self._session_lock:
            if (
                self._policy.max_session_sompi is not None
                and self._session_committed_sompi + self._session_reserved_sompi + amount
                > self._policy.max_session_sompi
            ):
                raise SpendDeniedError(
                    "session_cap_exceeded",
                    f"adding {amount} sompi would exceed max_session_sompi {self._policy.max_session_sompi}",
                )
            try:
                reservation = self._guard.reserve(amount, memo=memo)
                reservation_id = reservation.reservation_id
            except Exception as exc:
                raise SpendDeniedError("spend_guard_denied", f"{type(exc).__name__}: {exc}") from exc
            if not isinstance(reservation_id, str) or not reservation_id:
                raise SpendDeniedError("spend_guard_denied", "spend guard returned no reservation_id")
            self._session_reserved_sompi += amount

        started = self._clock()
        try:
            response = await self._transport.send(candidate, mode, amount, request)
        except PaymentNotSentError:
            async with self._session_lock:
                self._session_reserved_sompi -= amount
            self._guard.release(reservation_id)
            return None
        except PaymentSentError as exc:
            async with self._session_lock:
                self._session_reserved_sompi -= amount
                self._session_committed_sompi += amount
            self._guard.commit(reservation_id, actual_sompi=amount, tx_id=exc.tx_id)
            self._failures += 1
            raise RouteError("delivery_failed", f"payment may have been sent: {exc}") from exc
        except BaseException:
            async with self._session_lock:
                self._session_reserved_sompi -= amount
            self._guard.release(reservation_id)
            raise

        elapsed = (self._clock() - started) * 1000.0
        latency_ms = elapsed if math.isfinite(elapsed) and elapsed > 0 else 0.0

        if not 200 <= response.status_code < 300:
            async with self._session_lock:
                self._session_reserved_sompi -= amount
                self._session_committed_sompi += amount
            self._guard.commit(reservation_id, actual_sompi=amount, tx_id=response.tx_id)
            self._failures += 1
            raise RouteError("delivery_failed", f"provider answered {response.status_code} after payment")

        try:
            result = RouteResult(
                provider_url=candidate.provider_url,
                payment_mode=mode,
                amount_sompi=amount,
                latency_ms=latency_ms,
                response_sha256=hashlib.sha256(response.body).hexdigest(),
                data=_parse_data(response),
            )
        finally:
            async with self._session_lock:
                self._session_reserved_sompi -= amount
                self._session_committed_sompi += amount
            self._guard.commit(reservation_id, actual_sompi=amount, tx_id=response.tx_id)
        self._failures = 0
        return result
