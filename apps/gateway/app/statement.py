"""Merchant operator statement models and loader (KasRelay Phase 3 a1/a2).

Reporting only, computed from existing tables. No new table, no migration, no custody,
and no change to fee %, treasury, or mainnet settings. The HTTP route lives in api_routes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator
from sqlalchemy import BigInteger, String, case, desc, exists, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.expression import cast, null

from app.channels import close_figures, recorded_channel_close_fee_bps
from app.channels.voucher import CLOSE_FEE_BPS, VoucherError
from app.config import get_settings
from app.models import Channel, ChannelStatus, Endpoint, PrepaidDeposit, Settlement, SettlementStatus
from app.schemas import SLUG_RE

Hex64 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Sompi = Annotated[StrictInt, Field(ge=0)]
Slug = Annotated[StrictStr, Field(pattern=SLUG_RE)]

STATEMENT_PAGE_DEFAULT: Literal[50] = 50
STATEMENT_PAGE_MAX: Literal[200] = 200
STATEMENT_OFFSET_MAX: int = 2**63 - 1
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
    offset: Annotated[StrictInt, Field(ge=0, le=STATEMENT_OFFSET_MAX)] = 0

    @model_validator(mode="after")
    def start_before_end(self) -> Self:
        if self.start is not None and self.end is not None and _as_utc(self.start) >= _as_utc(self.end):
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
    offset: Annotated[StrictInt, Field(ge=0, le=STATEMENT_OFFSET_MAX)]
    totals: OperatorStatementTotals
    rows: list[OperatorStatementRow]


class StatementDataError(Exception):
    """A stored channel close cannot be reported without inventing amounts."""

    def __init__(self, channel_id: str, code: str) -> None:
        self.channel_id = channel_id
        self.code = code
        super().__init__(f"statement data error: channel {channel_id} close is {code}")


def channel_statement_amounts(
    status: ChannelStatus, last_settled_sompi: int, close_fee_bps: int = CLOSE_FEE_BPS
) -> tuple[int, int, int]:
    """`(gross, fee, net)` for a closed or refunded channel.

    A close uses a3's `close_figures` (itself derived from the existing `close_fee`):
    gross = settled, fee = output 1, net = merchant output 0. A timeout refund never
    pays the merchant or the treasury, so all three are 0 (`last_settled_sompi` stays
    informational on the row). Infeasible closes (`close_figures` raises) are not
    given invented amounts. `close_fee_bps` is the channel covenant's rate (150 for a channel opened on the earlier
    1.5 % covenant).
    """
    if last_settled_sompi < 0:
        raise ValueError("last_settled_sompi must be >= 0")
    if status is ChannelStatus.REFUNDED:
        return 0, 0, 0
    if status is not ChannelStatus.CLOSED:
        raise ValueError("only closed or refunded channels appear on the statement")
    figures = close_figures(last_settled_sompi, close_fee_bps)
    return figures.settled_sompi, figures.close_fee_sompi, figures.merchant_output_sompi


def _as_utc(value: datetime) -> datetime:
    """Treat a naive datetime as UTC, matching `resolve_period` / analytics."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _as_int(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise TypeError(f"unsupported statement amount type: {type(value)!r}")
    return int(value)


def _endpoint_scope(slug: str | None, kind: str | None) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if slug is not None:
        filters.append(Endpoint.slug == slug)
    if kind is not None:
        filters.append(Endpoint.agent_roles.contains([kind]))
    return filters


def _channel_amounts(
    status: ChannelStatus, last_settled_sompi: int, channel_id: str, close_fee_bps: int = CLOSE_FEE_BPS
) -> tuple[int, int, int]:
    try:
        return channel_statement_amounts(status, last_settled_sompi, close_fee_bps)
    except VoucherError as exc:
        raise StatementDataError(channel_id, exc.code) from exc


def _status_for_row_type(row_type: StatementRowType) -> ChannelStatus:
    if row_type is StatementRowType.CHANNEL_CLOSE:
        return ChannelStatus.CLOSED
    return ChannelStatus.REFUNDED


async def load_operator_statement(
    session: AsyncSession,
    *,
    merchant_id: UUID,
    period_start: datetime,
    period_end: datetime,
    slug: str | None,
    kind: str | None,
    limit: int,
    offset: int,
) -> OperatorStatement:
    """Build the statement from existing tables. Totals are period-wide aggregates, not the page sum."""
    endpoint_scope = _endpoint_scope(slug, kind)
    occurred = func.coalesce(Settlement.settled_at, Settlement.created_at)
    not_prepaid = ~exists(select(PrepaidDeposit.id).where(PrepaidDeposit.settlement_id == Settlement.id))

    settlement_filters = [
        Settlement.merchant_id == merchant_id,
        Settlement.status == SettlementStatus.SETTLED,
        occurred >= period_start,
        occurred < period_end,
        not_prepaid,
        *endpoint_scope,
    ]
    prepaid_filters = [
        PrepaidDeposit.merchant_id == merchant_id,
        PrepaidDeposit.created_at >= period_start,
        PrepaidDeposit.created_at < period_end,
        *endpoint_scope,
    ]
    channel_filters = [
        Channel.merchant_id == merchant_id,
        Endpoint.merchant_id == merchant_id,
        Channel.status.in_((ChannelStatus.CLOSED, ChannelStatus.REFUNDED)),
        Channel.close_tx_id.is_not(None),
        Channel.updated_at >= period_start,
        Channel.updated_at < period_end,
        *endpoint_scope,
    ]

    settlement_totals = (
        await session.execute(
            select(
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.amount_sompi), 0),
                func.coalesce(func.sum(Settlement.fee_amount_sompi), 0),
                func.coalesce(func.sum(Settlement.merchant_amount_sompi), 0),
            )
            .join(Endpoint, Endpoint.id == Settlement.endpoint_id)
            .where(*settlement_filters)
        )
    ).one()
    prepaid_totals = (
        await session.execute(
            select(
                func.count(PrepaidDeposit.id),
                func.coalesce(func.sum(PrepaidDeposit.deposit_sompi), 0),
                func.coalesce(func.sum(PrepaidDeposit.fee_sompi), 0),
                func.coalesce(func.sum(PrepaidDeposit.credit_sompi), 0),
            )
            .join(Settlement, Settlement.id == PrepaidDeposit.settlement_id)
            .join(Endpoint, Endpoint.id == Settlement.endpoint_id)
            .where(*prepaid_filters)
        )
    ).one()

    channel_rows = (
        await session.execute(
            select(
                Channel.status,
                Channel.last_settled_sompi,
                Channel.covenant_id,
                Channel.script_public_key,
                Channel.buyer_pubkey,
                Channel.merchant_pubkey,
                Channel.timeout_daa,
            )
            .join(Endpoint, Endpoint.slug == Channel.slug)
            .where(*channel_filters)
        )
    ).all()
    channel_amounts: dict[str, tuple[int, int, int]] = {}
    channel_count = 0
    channel_gross = 0
    channel_fee = 0
    channel_net = 0
    settings = get_settings()
    for status, settled, covenant, spk, buyer, merchant, timeout in channel_rows:
        channel_key = str(covenant).strip()
        fee_bps = recorded_channel_close_fee_bps(
            settings,
            script_public_key=str(spk),
            buyer_pubkey=str(buyer),
            merchant_pubkey=str(merchant),
            timeout_daa=_as_int(timeout),
        )
        amounts = _channel_amounts(ChannelStatus(status), _as_int(settled), channel_key, fee_bps)
        channel_amounts[channel_key] = amounts
        channel_count += 1
        channel_gross += amounts[0]
        channel_fee += amounts[1]
        channel_net += amounts[2]

    totals = OperatorStatementTotals(
        row_count=_as_int(settlement_totals[0]) + _as_int(prepaid_totals[0]) + channel_count,
        gross_sompi=_as_int(settlement_totals[1]) + _as_int(prepaid_totals[1]) + channel_gross,
        fee_sompi=_as_int(settlement_totals[2]) + _as_int(prepaid_totals[2]) + channel_fee,
        net_sompi=_as_int(settlement_totals[3]) + _as_int(prepaid_totals[3]) + channel_net,
    )

    none_str = cast(null(), String)
    none_int = cast(null(), BigInteger)
    settlement_select = (
        select(
            literal(StatementRowType.ON_CHAIN_SETTLEMENT.value, type_=String).label("type"),
            occurred.label("occurred_at"),
            Endpoint.slug.label("slug"),
            Settlement.tx_id.label("tx_id"),
            Settlement.amount_sompi.label("gross_sompi"),
            Settlement.fee_amount_sompi.label("fee_sompi"),
            Settlement.merchant_amount_sompi.label("net_sompi"),
            none_str.label("channel_id"),
            none_int.label("last_settled_sompi"),
        )
        .join(Endpoint, Endpoint.id == Settlement.endpoint_id)
        .where(*settlement_filters)
    )
    prepaid_select = (
        select(
            literal(StatementRowType.PREPAID_DEPOSIT.value, type_=String).label("type"),
            PrepaidDeposit.created_at.label("occurred_at"),
            Endpoint.slug.label("slug"),
            PrepaidDeposit.tx_id.label("tx_id"),
            PrepaidDeposit.deposit_sompi.label("gross_sompi"),
            PrepaidDeposit.fee_sompi.label("fee_sompi"),
            PrepaidDeposit.credit_sompi.label("net_sompi"),
            none_str.label("channel_id"),
            none_int.label("last_settled_sompi"),
        )
        .join(Settlement, Settlement.id == PrepaidDeposit.settlement_id)
        .join(Endpoint, Endpoint.id == Settlement.endpoint_id)
        .where(*prepaid_filters)
    )
    channel_type = cast(
        case(
            (Channel.status == ChannelStatus.CLOSED, StatementRowType.CHANNEL_CLOSE.value),
            (Channel.status == ChannelStatus.REFUNDED, StatementRowType.CHANNEL_REFUND.value),
        ),
        String,
    )
    channel_select = (
        select(
            channel_type.label("type"),
            Channel.updated_at.label("occurred_at"),
            Channel.slug.label("slug"),
            func.rtrim(Channel.close_tx_id).label("tx_id"),
            none_int.label("gross_sompi"),
            none_int.label("fee_sompi"),
            none_int.label("net_sompi"),
            func.rtrim(Channel.covenant_id).label("channel_id"),
            Channel.last_settled_sompi.label("last_settled_sompi"),
        )
        .join(Endpoint, Endpoint.slug == Channel.slug)
        .where(*channel_filters)
    )
    unioned = union_all(settlement_select, prepaid_select, channel_select).subquery("statement_rows")
    page = (
        await session.execute(
            select(unioned)
            .order_by(desc(unioned.c.occurred_at), desc(unioned.c.tx_id), unioned.c.type.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    rows: list[OperatorStatementRow] = []
    for row in page:
        row_type = StatementRowType(row.type)
        is_channel = row_type in (StatementRowType.CHANNEL_CLOSE, StatementRowType.CHANNEL_REFUND)
        gross, fee, net = _as_int(row.gross_sompi), _as_int(row.fee_sompi), _as_int(row.net_sompi)
        tx_id = str(row.tx_id).strip() if is_channel else str(row.tx_id)
        channel_id: str | None = str(row.channel_id).strip() if is_channel and row.channel_id is not None else None
        last_settled: int | None = (
            _as_int(row.last_settled_sompi) if is_channel and row.last_settled_sompi is not None else None
        )
        if is_channel:
            if channel_id is not None and channel_id in channel_amounts:
                gross, fee, net = channel_amounts[channel_id]
            elif channel_id is not None and last_settled is not None:
                gross, fee, net = _channel_amounts(_status_for_row_type(row_type), last_settled, channel_id)
            else:
                raise StatementDataError(channel_id or tx_id, "missing_channel_fields")
        rows.append(
            OperatorStatementRow(
                type=row_type,
                occurred_at=row.occurred_at,
                slug=row.slug,
                tx_id=tx_id,
                gross_sompi=gross,
                fee_sompi=fee,
                net_sompi=net,
                channel_id=channel_id,
                last_settled_sompi=last_settled,
            )
        )
    return OperatorStatement(
        period_start=period_start,
        period_end=period_end,
        limit=limit,
        offset=offset,
        totals=totals,
        rows=rows,
    )
