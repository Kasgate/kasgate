"""Buyer/agent expected-price pinning validation and fail-closed enforcement for GateKeeper."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

HEADER_EXPECTED_PRICE_SOMPI = "X-KasGate-Expected-Price-Sompi"
HEADER_MAX_DRIFT_BPS = "X-KasGate-Max-Drift-Bps"
HEADER_MAX_PRICE_SOMPI = "X-KasGate-Max-Price-Sompi"
MAX_DRIFT_BPS_LIMIT = 100_000

_POSITIVE_INT_RE = re.compile(r"^[1-9][0-9]{0,24}$")
_NONNEG_INT_RE = re.compile(r"^(0|[1-9][0-9]{0,9})$")


@dataclass(frozen=True, slots=True)
class PricePin:
    """Validated expected-price pin for GateKeeper routing."""

    expected_price_sompi: int | None
    max_drift_bps: int
    max_price_sompi: int | None

    def max_allowed_price_sompi(self) -> int:
        candidates: list[int] = []
        if self.expected_price_sompi is not None:
            candidates.append((self.expected_price_sompi * (10_000 + self.max_drift_bps)) // 10_000)
        if self.max_price_sompi is not None:
            candidates.append(self.max_price_sompi)
        return min(candidates)


class InvalidPricePinError(ValueError):
    """Raised when price-pinning headers or parameters are malformed."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "invalid_price_pin"
        self.message = message


class PriceDriftExceededError(Exception):
    """Raised fail-closed when candidate price exceeds the buyer's price pin."""

    def __init__(
        self,
        *,
        quoted_price_sompi: int,
        expected_price_sompi: int | None,
        max_allowed_price_sompi: int,
    ) -> None:
        super().__init__(f"quoted price {quoted_price_sompi} sompi exceeds max allowed {max_allowed_price_sompi} sompi")
        self.code = "price_drift_exceeded"
        self.quoted_price_sompi = quoted_price_sompi
        self.expected_price_sompi = expected_price_sompi
        self.max_allowed_price_sompi = max_allowed_price_sompi


def _header_values(headers: Any, name: str) -> list[str]:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        return [str(v) for v in getlist(name)]
    if isinstance(headers, Mapping):
        lower = name.lower()
        for k, v in headers.items():
            if str(k).lower() == lower and v is not None:
                return [str(v)]
    return []


def parse_price_pin_headers(headers: Any) -> PricePin | None:
    """Strictly parse X-KasGate price-pinning headers (fail-closed on any malformed input)."""
    exp_vals = _header_values(headers, HEADER_EXPECTED_PRICE_SOMPI)
    drift_vals = _header_values(headers, HEADER_MAX_DRIFT_BPS)
    max_vals = _header_values(headers, HEADER_MAX_PRICE_SOMPI)
    if not exp_vals and not drift_vals and not max_vals:
        return None
    if len(exp_vals) > 1 or len(drift_vals) > 1 or len(max_vals) > 1:
        raise InvalidPricePinError("duplicate price-pinning header is not allowed")

    expected: int | None = None
    if exp_vals:
        if not _POSITIVE_INT_RE.fullmatch(exp_vals[0]):
            raise InvalidPricePinError(f"{HEADER_EXPECTED_PRICE_SOMPI} must be a positive integer string")
        expected = int(exp_vals[0])

    max_price: int | None = None
    if max_vals:
        if not _POSITIVE_INT_RE.fullmatch(max_vals[0]):
            raise InvalidPricePinError(f"{HEADER_MAX_PRICE_SOMPI} must be a positive integer string")
        max_price = int(max_vals[0])

    max_drift_bps = 0
    if drift_vals:
        if expected is None:
            raise InvalidPricePinError(f"{HEADER_MAX_DRIFT_BPS} requires {HEADER_EXPECTED_PRICE_SOMPI}")
        if not _NONNEG_INT_RE.fullmatch(drift_vals[0]):
            raise InvalidPricePinError(f"{HEADER_MAX_DRIFT_BPS} must be a non-negative integer string")
        max_drift_bps = int(drift_vals[0])
        if max_drift_bps > MAX_DRIFT_BPS_LIMIT:
            raise InvalidPricePinError(f"{HEADER_MAX_DRIFT_BPS} must be at most {MAX_DRIFT_BPS_LIMIT}")

    return PricePin(expected_price_sompi=expected, max_drift_bps=max_drift_bps, max_price_sompi=max_price)


def build_price_pin(
    *,
    expected_price_sompi: int | None = None,
    max_drift_bps: int | None = None,
    max_price_sompi: int | None = None,
) -> PricePin | None:
    if expected_price_sompi is None and max_drift_bps is None and max_price_sompi is None:
        return None
    if expected_price_sompi is not None and (
        isinstance(expected_price_sompi, bool) or not isinstance(expected_price_sompi, int) or expected_price_sompi <= 0
    ):
        raise InvalidPricePinError("expected_price_sompi must be a positive integer")
    if max_price_sompi is not None and (
        isinstance(max_price_sompi, bool) or not isinstance(max_price_sompi, int) or max_price_sompi <= 0
    ):
        raise InvalidPricePinError("max_price_sompi must be a positive integer")
    if max_drift_bps is not None:
        if (
            isinstance(max_drift_bps, bool)
            or not isinstance(max_drift_bps, int)
            or max_drift_bps < 0
            or max_drift_bps > MAX_DRIFT_BPS_LIMIT
        ):
            raise InvalidPricePinError(f"max_drift_bps must be an integer between 0 and {MAX_DRIFT_BPS_LIMIT}")
        if expected_price_sompi is None:
            raise InvalidPricePinError("max_drift_bps requires expected_price_sompi")
    return PricePin(
        expected_price_sompi=expected_price_sompi,
        max_drift_bps=0 if max_drift_bps is None else max_drift_bps,
        max_price_sompi=max_price_sompi,
    )


def enforce_price_pin(pin: PricePin | None, quoted_price_sompi: int) -> None:
    """Raise PriceDriftExceededError fail-closed if quoted_price_sompi exceeds pin ceiling."""
    if pin is None:
        return
    max_allowed = pin.max_allowed_price_sompi()
    if quoted_price_sompi > max_allowed:
        raise PriceDriftExceededError(
            quoted_price_sompi=quoted_price_sompi,
            expected_price_sompi=pin.expected_price_sompi,
            max_allowed_price_sompi=max_allowed,
        )
