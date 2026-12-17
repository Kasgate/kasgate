"""Pure helpers behind the merchant channel API: fee at close, close-by window and closability."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.channels.covenant import SAFETY_MARGIN_DAA
from app.channels.voucher import (
    CLOSE_FEE_BPS,
    MAX_FEE_BASE_SOMPI,
    MIN_OUTPUT_SOMPI,
    VoucherError,
    close_fee,
    close_fee_for_bps,
    require_close_fee_bps,
)

DAA_PER_SECOND: Final = 10

_STRICT = ConfigDict(strict=True, frozen=True, extra="forbid")


class CloseBy(BaseModel):
    model_config = _STRICT

    close_by_daa: int
    refund_after_daa: int
    approx_close_by: datetime


class CloseFigures(BaseModel):
    """The exact close payout the covenant checks: output 0 = merchant (`settled - fee`), output 1 = treasury (`fee`).

    Buyer change (output 2) and the miner fee are not part of this split; they come from `capacity - settled`.
    `close_fee_bps` is the channel covenant's rate: 100 for channels opened on `channel.sil`, 150 for channels opened
    on the earlier 1.5 % covenant.
    """

    model_config = _STRICT

    settled_sompi: Annotated[StrictInt, Field(ge=0, le=MAX_FEE_BASE_SOMPI)]
    close_fee_sompi: Annotated[StrictInt, Field(ge=MIN_OUTPUT_SOMPI)]
    merchant_output_sompi: Annotated[StrictInt, Field(ge=MIN_OUTPUT_SOMPI)]
    treasury_output_sompi: Annotated[StrictInt, Field(ge=MIN_OUTPUT_SOMPI)]
    close_fee_bps: StrictInt = CLOSE_FEE_BPS

    @model_validator(mode="after")
    def _matches_close_fee_rule(self) -> "CloseFigures":
        require_close_fee_bps(self.close_fee_bps)
        fee = close_fee_for_bps(self.settled_sompi, self.close_fee_bps)
        merchant = self.settled_sompi - fee
        if self.close_fee_sompi != fee or self.treasury_output_sompi != fee or self.merchant_output_sompi != merchant:
            raise ValueError(
                "close figures must be output 0 = settled - close_fee(settled), output 1 = close_fee(settled)"
            )
        if not closable(self.settled_sompi, self.close_fee_bps):
            raise ValueError("settled_sompi is below the close threshold")
        return self


def close_by(open_daa: int, timeout_daa: int, current_daa: int, now: datetime | None = None) -> CloseBy:
    """Voucher cutoff (`open_daa + timeout_daa - 36000`), refund window start and approx. wall time at 10 DAA/s."""
    cutoff = open_daa + timeout_daa - SAFETY_MARGIN_DAA
    base = now if now is not None else datetime.now(UTC)
    return CloseBy(
        close_by_daa=cutoff,
        refund_after_daa=open_daa + timeout_daa,
        approx_close_by=base + timedelta(seconds=(cutoff - current_daa) / DAA_PER_SECOND),
    )


def closable(settled_sompi: int, close_fee_bps: int = CLOSE_FEE_BPS) -> bool:
    """The contract only accepts a close whose seller output (`settled - fee`) is at least 0.2 KAS."""
    return settled_sompi > 0 and settled_sompi - close_fee_for_bps(settled_sompi, close_fee_bps) >= MIN_OUTPUT_SOMPI


def close_figures(settled_sompi: int, close_fee_bps: int = CLOSE_FEE_BPS) -> CloseFigures:
    """Return the close split for a closable settled amount, derived from the existing `close_fee` rule.

    Output 0 (`merchant_output_sompi`) is `settled - close_fee(settled)`; output 1 (`treasury_output_sompi`) is
    the fee. Raises `VoucherError` (`out_of_range` or `close_infeasible`) when `close_fee` rejects the amount or
    the merchant output would be below the 0.2 KAS minimum. Does not change the fee formula. `close_fee_bps` is the
    channel covenant's rate (100 by default; 150 for a channel opened on the earlier 1.5 % covenant).
    """
    fee = close_fee_for_bps(settled_sompi, close_fee_bps)
    if not closable(settled_sompi, close_fee_bps):
        raise VoucherError("close_infeasible", "payout after the treasury fee is below the minimum output")
    return CloseFigures(
        settled_sompi=settled_sompi,
        close_fee_sompi=fee,
        merchant_output_sompi=settled_sompi - fee,
        treasury_output_sompi=fee,
        close_fee_bps=close_fee_bps,
    )


def check_close_outputs(
    settled_sompi: int,
    merchant_output_sompi: int,
    treasury_output_sompi: int,
    close_fee_bps: int = CLOSE_FEE_BPS,
) -> CloseFigures:
    """Accept only the unique legal close split; reject a 1-sompi underpay of either output."""
    expected = close_figures(settled_sompi, close_fee_bps)
    if (
        merchant_output_sompi != expected.merchant_output_sompi
        or treasury_output_sompi != expected.treasury_output_sompi
    ):
        raise VoucherError(
            "close_output_mismatch",
            "close outputs must be output 0 = settled - fee, output 1 = fee, exact to the sompi",
        )
    return expected


__all__ = [
    "CloseBy",
    "CloseFigures",
    "check_close_outputs",
    "closable",
    "close_by",
    "close_fee",
    "close_figures",
]
