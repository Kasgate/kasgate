"""Shared strict parsing and redaction helpers of the live swap providers (ChangeNOW, Changelly)."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from app.swap.types import SwapOrderStatus, SwapQuoteError

MAX_ERROR_CHARS: Final = 200
# Upper bound of a provider's opaque fixed-rate quote token (rateId). Live providers return tokens well over the
# 128-char default for other provider strings, so quote tokens get their own, wider bound.
MAX_RATE_ID_CHARS: Final = 1024
# Provider status -> router status (unknown statuses fail closed in the caller).
PROVIDER_STATUS_MAP: Final[dict[str, SwapOrderStatus]] = {
    "new": SwapOrderStatus.WAITING,
    "waiting": SwapOrderStatus.WAITING,
    "confirming": SwapOrderStatus.CONFIRMING,
    "verifying": SwapOrderStatus.CONFIRMING,
    "hold": SwapOrderStatus.CONFIRMING,
    "exchanging": SwapOrderStatus.EXCHANGING,
    "sending": SwapOrderStatus.SENDING,
    "finished": SwapOrderStatus.FINISHED,
    "failed": SwapOrderStatus.FAILED,
    "refunded": SwapOrderStatus.REFUNDED,
    "overdue": SwapOrderStatus.EXPIRED,
    "expired": SwapOrderStatus.EXPIRED,
}


def map_status(raw: object) -> SwapOrderStatus:
    if not isinstance(raw, str) or raw.strip().lower() not in PROVIDER_STATUS_MAP:
        raise SwapQuoteError(f"provider returned an unknown order status {str(raw)[:32]!r}")
    return PROVIDER_STATUS_MAP[raw.strip().lower()]


def redact(text: str, *secrets: str) -> str:
    """Remove every secret from a provider-supplied message and clip it (provider bodies may echo headers)."""
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned[:MAX_ERROR_CHARS]


def positive_decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise SwapQuoteError(f"provider field {field} is missing or not a number")
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise SwapQuoteError(f"provider field {field} is not a number") from None
    if not number.is_finite() or number <= 0:
        raise SwapQuoteError(f"provider field {field} must be positive")
    return number


def optional_decimal(value: object, field: str, default: Decimal) -> Decimal:
    return default if value is None or value == "" else positive_decimal(value, field)


def required_str(data: dict[str, Any], field: str, *, max_length: int = 128) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise SwapQuoteError(f"provider field {field} is missing or malformed")
    return value.strip()


def optional_hash(value: object) -> str | None:
    if isinstance(value, str) and value.strip() and len(value) <= 128:
        return value.strip()
    return None


def parse_time(value: object, default: datetime) -> datetime:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10**11 else value
        return datetime.fromtimestamp(seconds, UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return default
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return default
