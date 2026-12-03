"""Pure helpers behind the merchant channel API: fee at close, close-by window and closability."""

from datetime import UTC, datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict

from app.channels.covenant import SAFETY_MARGIN_DAA
from app.channels.voucher import MIN_OUTPUT_SOMPI, close_fee

DAA_PER_SECOND: Final = 10


class CloseBy(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    close_by_daa: int
    refund_after_daa: int
    approx_close_by: datetime


def close_by(open_daa: int, timeout_daa: int, current_daa: int, now: datetime | None = None) -> CloseBy:
    """Voucher cutoff (`open_daa + timeout_daa - 36000`), refund window start and approx. wall time at 10 DAA/s."""
    cutoff = open_daa + timeout_daa - SAFETY_MARGIN_DAA
    base = now if now is not None else datetime.now(UTC)
    return CloseBy(
        close_by_daa=cutoff,
        refund_after_daa=open_daa + timeout_daa,
        approx_close_by=base + timedelta(seconds=(cutoff - current_daa) / DAA_PER_SECOND),
    )


def closable(settled_sompi: int) -> bool:
    """The contract only accepts a close whose seller output (`settled - fee`) is at least 0.2 KAS."""
    return settled_sompi > 0 and settled_sompi - close_fee(settled_sompi) >= MIN_OUTPUT_SOMPI


__all__ = ["CloseBy", "close_by", "close_fee", "closable"]
