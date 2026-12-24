"""Pricing abuse resistance: price-pinning enforcement, spike/cooldown tracking, circuit breaker, and SlashingHook."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any, Protocol, runtime_checkable

from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import SOMPI_PER_KAS, Settings
from app.models import Endpoint, EndpointPriceHistory

HEADER_EXPECTED_PRICE_SOMPI = "X-KasGate-Expected-Price-Sompi"
HEADER_MAX_DRIFT_BPS = "X-KasGate-Max-Drift-Bps"
HEADER_MAX_PRICE_SOMPI = "X-KasGate-Max-Price-Sompi"

MAX_DRIFT_BPS_LIMIT = 100_000
_POSITIVE_INT_RE = re.compile(r"^[1-9][0-9]{0,24}$")
_NONNEG_INT_RE = re.compile(r"^(0|[1-9][0-9]{0,9})$")


@dataclass(frozen=True, slots=True)
class PricePin:
    """Validated buyer/agent expected-price pin parsed from request headers."""

    expected_price_sompi: int | None
    max_drift_bps: int
    max_price_sompi: int | None

    def max_allowed_price_sompi(self) -> int:
        """Exact integer ceiling in sompi (zero floating-point math)."""
        candidates: list[int] = []
        if self.expected_price_sompi is not None:
            candidates.append((self.expected_price_sompi * (10_000 + self.max_drift_bps)) // 10_000)
        if self.max_price_sompi is not None:
            candidates.append(self.max_price_sompi)
        return min(candidates)


class InvalidPricePinError(ValueError):
    """Raised when a buyer sends malformed or inconsistent X-KasGate price-pinning headers."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class PriceChangeCooldownError(Exception):
    """Raised when a seller attempts repeated price hikes inside the configured cooldown window."""

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after_seconds = max(1, retry_after_seconds)


def _header_values(headers: Any, name: str) -> list[str]:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        raw_list = getlist(name)
        return [str(v) for v in raw_list]
    if isinstance(headers, Mapping):
        lower = name.lower()
        for k, v in headers.items():
            if str(k).lower() == lower and v is not None:
                return [str(v)]
    return []


def _parse_strict_positive_int(raw: str, header_name: str) -> int:
    if not _POSITIVE_INT_RE.fullmatch(raw):
        raise InvalidPricePinError(f"{header_name} must be a positive integer string in sompi")
    return int(raw)


def _parse_strict_drift_bps(raw: str) -> int:
    if not _NONNEG_INT_RE.fullmatch(raw):
        raise InvalidPricePinError(f"{HEADER_MAX_DRIFT_BPS} must be a non-negative integer string")
    value = int(raw)
    if value > MAX_DRIFT_BPS_LIMIT:
        raise InvalidPricePinError(f"{HEADER_MAX_DRIFT_BPS} must be at most {MAX_DRIFT_BPS_LIMIT}")
    return value


def parse_price_pin_headers(headers: Any) -> PricePin | None:
    """Parse and strictly validate optional X-KasGate price-pinning headers.

    Returns None when no price-pinning headers are present. Raises InvalidPricePinError on any malformed,
    negative, zero (for price headers), float, boolean, whitespace-padded, or duplicate header value.
    """
    exp_vals = _header_values(headers, HEADER_EXPECTED_PRICE_SOMPI)
    drift_vals = _header_values(headers, HEADER_MAX_DRIFT_BPS)
    max_vals = _header_values(headers, HEADER_MAX_PRICE_SOMPI)

    if not exp_vals and not drift_vals and not max_vals:
        return None
    if len(exp_vals) > 1:
        raise InvalidPricePinError(f"duplicate {HEADER_EXPECTED_PRICE_SOMPI} header is not allowed")
    if len(drift_vals) > 1:
        raise InvalidPricePinError(f"duplicate {HEADER_MAX_DRIFT_BPS} header is not allowed")
    if len(max_vals) > 1:
        raise InvalidPricePinError(f"duplicate {HEADER_MAX_PRICE_SOMPI} header is not allowed")

    expected = _parse_strict_positive_int(exp_vals[0], HEADER_EXPECTED_PRICE_SOMPI) if exp_vals else None
    max_price = _parse_strict_positive_int(max_vals[0], HEADER_MAX_PRICE_SOMPI) if max_vals else None
    if drift_vals:
        if expected is None:
            raise InvalidPricePinError(f"{HEADER_MAX_DRIFT_BPS} requires {HEADER_EXPECTED_PRICE_SOMPI}")
        max_drift_bps = _parse_strict_drift_bps(drift_vals[0])
    else:
        max_drift_bps = 0

    return PricePin(expected_price_sompi=expected, max_drift_bps=max_drift_bps, max_price_sompi=max_price)


def invalid_price_pin_response(message: str) -> JSONResponse:
    """Fail-closed HTTP 400 response for malformed price-pinning headers."""
    return JSONResponse(
        status_code=400,
        content={
            "error": "invalid_price_pin",
            "code": "invalid_price_pin",
            "message": message,
        },
    )


def price_drift_exceeded_response(pin: PricePin, quoted_price_sompi: int) -> JSONResponse:
    """Fail-closed HTTP 409 response when live endpoint price exceeds the buyer's pin."""
    max_allowed = pin.max_allowed_price_sompi()
    return JSONResponse(
        status_code=409,
        content={
            "error": "price_drift_exceeded",
            "code": "price_drift_exceeded",
            "message": "quoted endpoint price exceeds buyer price pin",
            "quoted_price_sompi": quoted_price_sompi,
            "expected_price_sompi": pin.expected_price_sompi,
            "max_allowed_price_sompi": max_allowed,
        },
    )


def check_price_pin_response(headers: Any, quoted_price_sompi: int) -> JSONResponse | None:
    """Validate headers and enforce buyer price pin against quoted_price_sompi; returns error response or None."""
    try:
        pin = parse_price_pin_headers(headers)
    except InvalidPricePinError as exc:
        return invalid_price_pin_response(exc.message)
    if pin is None:
        return None
    if quoted_price_sompi > pin.max_allowed_price_sompi():
        return price_drift_exceeded_response(pin, quoted_price_sompi)
    return None


def compute_pct_change_bps(old_price_sompi: int, new_price_sompi: int) -> int:
    """Exact integer percentage change in basis points (zero floating-point math)."""
    if old_price_sompi <= 0:
        return 0
    diff = new_price_sompi - old_price_sompi
    if diff >= 0:
        return (diff * 10_000) // old_price_sompi
    return -((-diff * 10_000) // old_price_sompi)


def is_price_spike(old_price_sompi: int, new_price_sompi: int, threshold_bps: int) -> bool:
    """Return True when a price hike meets or exceeds threshold_bps (exact integer math)."""
    if old_price_sompi <= 0 or new_price_sompi <= old_price_sompi:
        return False
    return (new_price_sompi - old_price_sompi) * 10_000 >= old_price_sompi * threshold_bps


def spike_threshold_price(baseline_sompi: int, threshold_bps: int) -> int:
    """Lowest integer price that still counts as spiked versus `baseline_sompi` (exact integer math)."""
    return (baseline_sompi * (10_000 + threshold_bps)) // 10_000


async def active_spike_baseline(
    session: AsyncSession,
    endpoint: Endpoint,
    settings: Settings,
    moment: datetime,
) -> int | None:
    """Pre-spike baseline when `endpoint` still carries a spike warning from inside the spike window.

    Returns None when the endpoint is not spike flagged or when every spike-flagged history row is older than
    `price_change_cooldown_seconds` (a cooldown of 0 disables expiry). The baseline is the earliest in-window
    spike row's `old_price_sompi`, or the preserved `previous_price_sompi` when that is lower.
    """
    if not endpoint.price_spike_warning:
        return None
    stmt = select(EndpointPriceHistory.old_price_sompi).where(
        EndpointPriceHistory.endpoint_id == endpoint.id,
        EndpointPriceHistory.spike_flagged.is_(True),
    )
    if settings.price_change_cooldown_seconds > 0:
        stmt = stmt.where(
            EndpointPriceHistory.created_at >= moment - timedelta(seconds=settings.price_change_cooldown_seconds)
        )
    rows = (
        (await session.execute(stmt.order_by(EndpointPriceHistory.created_at.asc(), EndpointPriceHistory.id.asc())))
        .scalars()
        .all()
    )
    candidates = [int(v) for v in rows if int(v) > 0]
    preserved = endpoint.previous_price_sompi
    if candidates and preserved is not None and preserved > 0:
        candidates.append(int(preserved))
    if not candidates:
        return None
    return min(candidates)


USD_MICROS_PER_USD: int = 1_000_000


class PriceOracleUnavailableError(Exception):
    """Raised when a USD-denominated price change cannot be converted to effective sompi."""


def usd_micros_to_effective_sompi(price_usd_micros: int, kas_usd_rate: Decimal) -> int:
    """Effective sompi value of a micro-USD price: ceil(usd / rate * SOMPI_PER_KAS), without the min-price floor.

    The floor is omitted so proportional USD changes stay proportional in effective sompi. Decimal only.
    """
    if price_usd_micros <= 0:
        raise ValueError("price_usd_micros must be positive")
    if isinstance(kas_usd_rate, bool) or not isinstance(kas_usd_rate, Decimal):
        raise PriceOracleUnavailableError("KAS/USD rate is unavailable")
    if not kas_usd_rate.is_finite() or kas_usd_rate <= 0:
        raise PriceOracleUnavailableError("KAS/USD rate is unavailable")
    sompi = (
        Decimal(price_usd_micros) * Decimal(SOMPI_PER_KAS) / (Decimal(USD_MICROS_PER_USD) * kas_usd_rate)
    ).to_integral_value(rounding=ROUND_CEILING)
    return max(1, int(sompi))


async def effective_price_sompi(
    price_currency: Any,
    price_sompi: int | None,
    price_usd_micros: int | None,
    oracle: Any,
    *,
    rate_cache: dict[str, Decimal] | None = None,
) -> int | None:
    """Effective integer sompi price of an endpoint snapshot, converting USD prices with the live FX oracle.

    Fails closed with PriceOracleUnavailableError when a USD price cannot be converted.
    """
    currency = getattr(price_currency, "value", price_currency)
    if str(currency) == "USD":
        if price_usd_micros is None:
            return None
        cache = rate_cache if rate_cache is not None else {}
        if "rate" not in cache:
            try:
                rate = await oracle.get_rate()
            except Exception as exc:
                raise PriceOracleUnavailableError("KAS/USD rate is unavailable") from exc
            if not isinstance(rate, Decimal):
                raise PriceOracleUnavailableError("KAS/USD rate is unavailable")
            cache["rate"] = rate
        return usd_micros_to_effective_sompi(int(price_usd_micros), cache["rate"])
    return None if price_sompi is None else int(price_sompi)


async def record_and_guard_price_change(
    session: AsyncSession,
    endpoint: Endpoint,
    old_price_sompi: int | None,
    new_price_sompi: int | None,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> EndpointPriceHistory | None:
    """Enforce price-hike cooldowns, update endpoint spike/history fields, and insert a history row."""
    if old_price_sompi is None or new_price_sompi is None or old_price_sompi == new_price_sompi:
        return None
    moment = now or datetime.now(UTC)
    is_hike = new_price_sompi > old_price_sompi

    if is_hike and settings.price_change_cooldown_seconds > 0:
        window_start = moment - timedelta(seconds=settings.price_change_cooldown_seconds)
        recent_hikes = (
            await session.execute(
                select(func.count(EndpointPriceHistory.id)).where(
                    EndpointPriceHistory.endpoint_id == endpoint.id,
                    EndpointPriceHistory.new_price_sompi > EndpointPriceHistory.old_price_sompi,
                    EndpointPriceHistory.created_at >= window_start,
                )
            )
        ).scalar_one()
        if int(recent_hikes) >= settings.price_spike_max_hikes_in_cooldown:
            raise PriceChangeCooldownError(
                "price hike blocked by cooldown policy; wait before raising this endpoint's price again",
                retry_after_seconds=settings.price_change_cooldown_seconds,
            )

    pct_change_bps = compute_pct_change_bps(old_price_sompi, new_price_sompi)
    spike_flagged = is_price_spike(old_price_sompi, new_price_sompi, settings.price_spike_threshold_bps)
    threshold_bps = settings.price_spike_threshold_bps
    active_baseline = await active_spike_baseline(session, endpoint, settings, moment)

    if spike_flagged:
        # A fresh spike keeps the original pre-spike baseline while an earlier spike is still active.
        endpoint.price_spike_warning = True
        endpoint.previous_price_sompi = active_baseline if active_baseline is not None else old_price_sompi
    elif active_baseline is not None and new_price_sompi >= spike_threshold_price(active_baseline, threshold_bps):
        # Small cuts or non-spike updates that stay at or above the spike threshold must not wipe the warning.
        endpoint.price_spike_warning = True
        endpoint.previous_price_sompi = active_baseline
    else:
        # Cleared once the price drops strictly below the spike threshold or the spike window has expired.
        endpoint.price_spike_warning = False
        endpoint.previous_price_sompi = old_price_sompi
    endpoint.price_updated_at = moment

    entry = EndpointPriceHistory(
        id=uuid.uuid4(),
        endpoint_id=endpoint.id,
        old_price_sompi=old_price_sompi,
        new_price_sompi=new_price_sompi,
        pct_change_bps=pct_change_bps,
        spike_flagged=spike_flagged,
        created_at=moment,
    )
    session.add(entry)
    return entry


def format_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.isoformat().replace("+00:00", "Z")


def is_endpoint_circuit_broken(endpoint: Endpoint, *, now: datetime | None = None) -> bool:
    until = endpoint.circuit_broken_until
    if until is None:
        return False
    moment = now or datetime.now(UTC)
    until_utc = until.astimezone(UTC) if until.tzinfo is not None else until.replace(tzinfo=UTC)
    return until_utc > moment


def circuit_broken_response(endpoint: Endpoint, *, now: datetime | None = None) -> JSONResponse:
    """Fail-closed HTTP 503 response while an endpoint is temporarily circuit-broken."""
    moment = now or datetime.now(UTC)
    until = endpoint.circuit_broken_until
    retry_after = 60
    if until is not None:
        until_utc = until.astimezone(UTC) if until.tzinfo is not None else until.replace(tzinfo=UTC)
        retry_after = max(1, math.ceil((until_utc - moment).total_seconds()))
    return JSONResponse(
        status_code=503,
        content={
            "error": "endpoint_circuit_broken",
            "code": "endpoint_circuit_broken",
            "message": "endpoint is temporarily circuit-broken due to verified disputes",
            "circuit_broken_until": format_iso_utc(until),
        },
        headers={"Retry-After": str(retry_after)},
    )


@dataclass(frozen=True, slots=True)
class VerifiedDisputeEvent:
    """Immutable event emitted to SlashingHook after a verified dispute is committed."""

    dispute_id: uuid.UUID
    endpoint_id: uuid.UUID
    endpoint_slug: str
    receipt_id: str
    txid: str
    payer_key: str
    reason: str
    reputation_score: int
    circuit_broken: bool
    circuit_broken_until: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class SlashingHookResult:
    """Result returned by a SlashingHook implementation."""

    handled: bool
    action: str
    slashed_sompi: int = 0


@runtime_checkable
class SlashingHook(Protocol):
    """Non-custodial extension seam for optional bonded/escrow slashing adapters."""

    async def on_verified_dispute(self, event: VerifiedDisputeEvent) -> SlashingHookResult: ...


class NoOpSlashingHook:
    """Default non-custodial adapter: records no custody movement and performs no slashing."""

    async def on_verified_dispute(self, event: VerifiedDisputeEvent) -> SlashingHookResult:
        _ = event
        return SlashingHookResult(handled=True, action="noop", slashed_sompi=0)
