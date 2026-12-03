"""KasRelay P3 a1: operator statement query/response models. Offline, no route."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.channels import close_fee, close_figures
from app.channels.voucher import VoucherError
from app.models import ChannelStatus
from app.statement import (
    STATEMENT_OFFSET_MAX,
    STATEMENT_PAGE_DEFAULT,
    STATEMENT_PAGE_MAX,
    OperatorStatement,
    OperatorStatementQuery,
    OperatorStatementRow,
    OperatorStatementTotals,
    StatementRowType,
    channel_statement_amounts,
)

SLUG = "weather"
TX = "ab" * 32
CHANNEL = "cd" * 32
WHEN = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _row(**overrides: object) -> OperatorStatementRow:
    data: dict[str, object] = {
        "type": StatementRowType.ON_CHAIN_SETTLEMENT,
        "occurred_at": WHEN,
        "slug": SLUG,
        "tx_id": TX,
        "gross_sompi": 60_000_000,
        "fee_sompi": 20_000_000,
        "net_sompi": 40_000_000,
    }
    data.update(overrides)
    return OperatorStatementRow.model_validate(data)


def test_query_defaults_match_settlements_paging() -> None:
    query = OperatorStatementQuery()
    assert query.limit == STATEMENT_PAGE_DEFAULT == 50
    assert query.offset == 0
    assert query.start is None and query.end is None
    assert query.slug is None and query.kind is None


def test_query_accepts_kaspa_node_kind_and_bounds() -> None:
    start = WHEN
    end = WHEN + timedelta(days=1)
    query = OperatorStatementQuery(start=start, end=end, slug=SLUG, kind="kaspa-node", limit=1, offset=200)
    assert query.kind == "kaspa-node"
    assert query.limit == 1 and query.offset == 200
    assert OperatorStatementQuery(offset=STATEMENT_OFFSET_MAX).offset == STATEMENT_OFFSET_MAX


@pytest.mark.parametrize(
    "payload",
    [
        {"limit": 0},
        {"limit": 201},
        {"limit": "50"},
        {"offset": -1},
        {"offset": "0"},
        {"offset": 2**63},
        {"kind": "research"},
        {"kind": "kaspa_node"},
        {"slug": "Weather"},
        {"slug": "bad slug"},
        {"start": WHEN, "end": WHEN},
        {"start": WHEN + timedelta(seconds=1), "end": WHEN},
        {"unknown": True},
    ],
    ids=[
        "limit-zero",
        "limit-too-high",
        "limit-string",
        "offset-negative",
        "offset-string",
        "offset-above-int64",
        "kind-other-role",
        "kind-underscore",
        "slug-case",
        "slug-space",
        "start-equals-end",
        "start-after-end",
        "extra-field",
    ],
)
def test_query_rejects_invalid_values(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        OperatorStatementQuery.model_validate(payload)


def test_query_accepts_mixed_naive_and_aware_bounds() -> None:
    naive_start = datetime(2026, 1, 1, 0, 0, 0)
    aware_end = datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC)
    assert OperatorStatementQuery(start=naive_start, end=aware_end).start == naive_start
    aware_start = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    naive_end = datetime(2026, 1, 2, 0, 0, 0)
    assert OperatorStatementQuery(start=aware_start, end=naive_end).end == naive_end
    with pytest.raises(ValidationError):
        OperatorStatementQuery(start=naive_end, end=aware_start)


def test_on_chain_and_prepaid_rows_forbid_channel_fields() -> None:
    on_chain = _row()
    assert on_chain.channel_id is None and on_chain.last_settled_sompi is None
    prepaid = _row(type=StatementRowType.PREPAID_DEPOSIT)
    assert prepaid.type is StatementRowType.PREPAID_DEPOSIT
    with pytest.raises(ValidationError, match="only set on channel rows"):
        _row(channel_id=CHANNEL)
    with pytest.raises(ValidationError, match="only set on channel rows"):
        _row(type=StatementRowType.PREPAID_DEPOSIT, last_settled_sompi=1)


def test_channel_rows_require_channel_fields_and_sum() -> None:
    settled = 40_000_000
    figures = close_figures(settled)
    row = _row(
        type=StatementRowType.CHANNEL_CLOSE,
        tx_id=CHANNEL,
        channel_id=CHANNEL,
        last_settled_sompi=settled,
        gross_sompi=figures.settled_sompi,
        fee_sompi=figures.close_fee_sompi,
        net_sompi=figures.merchant_output_sompi,
    )
    assert row.type is StatementRowType.CHANNEL_CLOSE
    with pytest.raises(ValidationError, match="channel rows require"):
        _row(type=StatementRowType.CHANNEL_CLOSE, gross_sompi=0, fee_sompi=0, net_sompi=0)
    with pytest.raises(ValidationError, match="gross_sompi must equal"):
        _row(gross_sompi=10, fee_sompi=1, net_sompi=1)


def test_row_rejects_extra_fields_and_loose_types() -> None:
    with pytest.raises(ValidationError):
        _row(note="nope")
    with pytest.raises(ValidationError):
        _row(gross_sompi="60000000")
    with pytest.raises(ValidationError):
        _row(tx_id=TX.upper())
    with pytest.raises(ValidationError):
        _row(type="settlement")


def test_channel_statement_amounts_close_uses_a3_close_figures() -> None:
    settled = 200_000_000
    figures = close_figures(settled)
    assert channel_statement_amounts(ChannelStatus.CLOSED, settled) == (
        figures.settled_sompi,
        figures.close_fee_sompi,
        figures.merchant_output_sompi,
    )
    assert figures.close_fee_sompi == close_fee(settled)
    assert figures.merchant_output_sompi + figures.treasury_output_sompi == settled


def test_channel_statement_amounts_close_rejects_infeasible_settled() -> None:
    with pytest.raises(VoucherError) as err:
        channel_statement_amounts(ChannelStatus.CLOSED, 39_999_999)
    assert err.value.code == "close_infeasible"


def test_channel_statement_amounts_refund_is_zero_even_if_vouchered() -> None:
    assert channel_statement_amounts(ChannelStatus.REFUNDED, 200_000_000) == (0, 0, 0)
    assert channel_statement_amounts(ChannelStatus.REFUNDED, 0) == (0, 0, 0)
    refund = _row(
        type=StatementRowType.CHANNEL_REFUND,
        tx_id=CHANNEL,
        channel_id=CHANNEL,
        last_settled_sompi=200_000_000,
        gross_sompi=0,
        fee_sompi=0,
        net_sompi=0,
    )
    assert refund.last_settled_sompi == 200_000_000
    assert (refund.gross_sompi, refund.fee_sompi, refund.net_sompi) == (0, 0, 0)


def test_channel_statement_amounts_rejects_open_or_negative() -> None:
    with pytest.raises(ValueError, match="only closed or refunded"):
        channel_statement_amounts(ChannelStatus.OPEN, 40_000_000)
    with pytest.raises(ValueError, match="must be >= 0"):
        channel_statement_amounts(ChannelStatus.CLOSED, -1)


def test_statement_totals_cover_the_period_not_just_the_page() -> None:
    totals = OperatorStatementTotals(row_count=3, gross_sompi=90, fee_sompi=30, net_sompi=60)
    body = OperatorStatement(
        period_start=WHEN,
        period_end=WHEN + timedelta(days=30),
        limit=STATEMENT_PAGE_MAX,
        offset=0,
        totals=totals,
        rows=[_row()],
    )
    assert body.totals.row_count == 3
    assert len(body.rows) == 1
    with pytest.raises(ValidationError, match="gross_sompi must equal"):
        OperatorStatementTotals(row_count=1, gross_sompi=10, fee_sompi=1, net_sompi=1)
    with pytest.raises(ValidationError):
        OperatorStatement.model_validate({**body.model_dump(), "extra": True})
