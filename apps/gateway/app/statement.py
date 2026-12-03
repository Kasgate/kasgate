"""Merchant operator statement models (KasRelay Phase 3 a1; route is a2).

Reporting only, computed from existing tables. No new table, no migration, no custody,
and no change to fee %, treasury, or mainnet settings.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from app.channels import close_figures
from app.models import ChannelStatus
from app.schemas import SLUG_RE

Hex64 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Sompi = Annotated[StrictInt, Field(ge=0)]
Slug = Annotated[StrictStr, Field(pattern=SLUG_RE)]

STATEMENT_PAGE_DEFAULT: Literal[50] = 50
STATEMENT_PAGE_MAX: Literal[200] = 200
STATEMENT_KIND_KASPA_NODE: Literal["kaspa-node"] = "kaspa-node"


class StatementModel(BaseModel):
    """Strict Pydantic v2 base for the operator statement contract."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class StatementRowType(StrEnum):
    ON_CHAIN_SETTLEMENT = "on_chain_settlement"
    PREPAID_DEPOSIT = "prepaid_deposit"
    CHANNEL_CLOSE = "channel_close"
    CHANNEL_REFUND = "channel_refund"


class OperatorStatementQuery(StatementModel):
    """Query params for `GET /v1/statement` (a2). Paging matches `GET /v1/settlements`."""

    start: datetime | None = None
    end: datetime | None = None
    slug: Slug | None = None
    kind: Literal["kaspa-node"] | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=STATEMENT_PAGE_MAX)] = STATEMENT_PAGE_DEFAULT
    offset: Annotated[StrictInt, Field(ge=0)] = 0

    @model_validator(mode="after")
    def start_before_end(self) -> Self:
        if self.start is not None and self.end is not None and self.start >= self.end:
            raise ValueError("start must be before end")
        return self


class OperatorStatementRow(StatementModel):
    """One statement line. Amounts are integer sompi from existing stored values or a3 `close_figures`."""

    type: StatementRowType
    occurred_at: datetime
    slug: Slug
    tx_id: Hex64
    gross_sompi: Sompi
    fee_sompi: Sompi
    net_sompi: Sompi
    channel_id: Hex64 | None = None
    last_settled_sompi: Sompi | None = None

    @model_validator(mode="after")
    def row_shape(self) -> Self:
        if self.gross_sompi != self.fee_sompi + self.net_sompi:
            raise ValueError("gross_sompi must equal fee_sompi + net_sompi")
        if self.type in (StatementRowType.CHANNEL_CLOSE, StatementRowType.CHANNEL_REFUND):
            if self.channel_id is None or self.last_settled_sompi is None:
                raise ValueError("channel rows require channel_id and last_settled_sompi")
        elif self.channel_id is not None or self.last_settled_sompi is not None:
            raise ValueError("channel_id and last_settled_sompi are only set on channel rows")
        return self


class OperatorStatementTotals(StatementModel):
    """Totals over the full filtered period, not just the current page."""

    row_count: Annotated[StrictInt, Field(ge=0)]
    gross_sompi: Sompi
    fee_sompi: Sompi
    net_sompi: Sompi

    @model_validator(mode="after")
    def totals_sum(self) -> Self:
        if self.gross_sompi != self.fee_sompi + self.net_sompi:
            raise ValueError("gross_sompi must equal fee_sompi + net_sompi")
        return self


class OperatorStatement(StatementModel):
    """Response body of `GET /v1/statement` (a2)."""

    period_start: datetime
    period_end: datetime
    limit: Annotated[StrictInt, Field(ge=1, le=STATEMENT_PAGE_MAX)]
    offset: Annotated[StrictInt, Field(ge=0)]
    totals: OperatorStatementTotals
    rows: list[OperatorStatementRow]


def channel_statement_amounts(status: ChannelStatus, last_settled_sompi: int) -> tuple[int, int, int]:
    """`(gross, fee, net)` for a closed or refunded channel.

    A close uses a3's `close_figures` (itself derived from the existing `close_fee`):
    gross = settled, fee = output 1, net = merchant output 0. A timeout refund never
    pays the merchant or the treasury, so all three are 0 (`last_settled_sompi` stays
    informational on the row). Infeasible closes (`close_figures` raises) are not
    given invented amounts.
    """
    if last_settled_sompi < 0:
        raise ValueError("last_settled_sompi must be >= 0")
    if status is ChannelStatus.REFUNDED:
        return 0, 0, 0
    if status is not ChannelStatus.CLOSED:
        raise ValueError("only closed or refunded channels appear on the statement")
    figures = close_figures(last_settled_sompi)
    return figures.settled_sompi, figures.close_fee_sompi, figures.merchant_output_sompi
