"""KasGate Pay merchant ops (Wave 3 Track A, testnet-10): durable pay_orders / pay_refunds and the pay.* webhooks.

Redis stays the fast checkout path; sessions of authenticated merchants are upserted here on create, and SETTLED sessions
of any registered merchant (merchant_authenticated records which) on confirm/settle, reconcile and refund. Refunds are
strictly non-custodial (the merchant pays the buyer from their own wallet).

Revision ID: 0021_pay_orders_refunds
Revises: 0020_private_hd_xpub_uses
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0021_pay_orders_refunds"
down_revision: str | None = "0020_private_hd_xpub_uses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_EVENTS = (
    "payment.settled",
    "prepaid.deposit",
    "prepaid.debit",
    "trial.used",
    "endpoint.created",
    "endpoint.updated",
    "prepaid.refund.requested",
    "prepaid.refund.paid",
    "prepaid.refund.rejected",
    "prepaid.refund.cancelled",
    "prepaid.refund.payout_reverted",
    "prepaid.credit.expired",
    "prepaid.credit.failed_delivery",
    "prepaid.credit.failed_delivery_shortfall",
    "channel.opened",
    "channel.closed",
    "channel.refunded",
)
_PAY_EVENTS = (
    "pay.kas_confirmed",
    "pay.stablecoin_settled",
    "pay.reconciled",
    "pay.refund_created",
    "pay.refund_completed",
)
_TEST_EVENT = "webhook.test"
_EVENT_CHECK = "ck_webhook_events_event_type_known"


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _event_check(values: Sequence[str]) -> None:
    op.drop_constraint(op.f(_EVENT_CHECK), "webhook_events", type_="check")
    op.create_check_constraint(op.f(_EVENT_CHECK), "webhook_events", f"event_type IN ({_sql(values)})")


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "pay_orders",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.String(length=40), nullable=False),
        sa.Column("merchant_id", sa.UUID(), nullable=False),
        sa.Column("order_id", sa.String(length=128), nullable=True),
        sa.Column("invoice_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("reconciliation_status", sa.String(length=24), server_default="pending", nullable=False),
        sa.Column("demo", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("merchant_authenticated", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("settlement_asset", sa.String(length=10), nullable=False),
        sa.Column("settlement_chain", sa.String(length=16), nullable=False),
        sa.Column("rail", sa.String(length=32), nullable=False),
        sa.Column("settlement_address", sa.String(length=128), nullable=False),
        sa.Column("deposit_address", sa.String(length=128), nullable=False),
        sa.Column("amount_usd", sa.Numeric(18, 2), nullable=False),
        sa.Column("gross_sompi", sa.BigInteger(), nullable=False),
        sa.Column("kas_usd_rate", sa.Numeric(20, 8), nullable=False),
        sa.Column("platform_fee_sompi", sa.BigInteger(), nullable=False),
        sa.Column("platform_fee_usd", sa.Numeric(18, 2), nullable=False),
        sa.Column("net_settlement_sompi", sa.BigInteger(), nullable=False),
        sa.Column("net_settlement_usd", sa.Numeric(18, 2), nullable=False),
        sa.Column("line_items", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("customer_refund_address", sa.String(length=128), nullable=True),
        sa.Column("payer_address", sa.String(length=128), nullable=True),
        sa.Column("kas_tx_id", sa.String(length=64), nullable=True),
        sa.Column("settlement_tx_hash", sa.String(length=128), nullable=True),
        sa.Column("settlement_mode", sa.String(length=16), nullable=True),
        sa.Column("receipt_id", sa.String(length=40), nullable=False),
        sa.Column("receipt_proof", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("itemized_receipt", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("rate_locked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rate_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refund_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("refunded_sompi", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("refunded_usd", sa.Numeric(18, 2), server_default="0", nullable=False),
        *_timestamps(),
        sa.CheckConstraint("status IN ('pending', 'settled')", name=op.f("ck_pay_orders_status_known")),
        sa.CheckConstraint(
            "reconciliation_status IN ('pending', 'kas_confirmed', 'stablecoin_settled', 'reconciled')",
            name=op.f("ck_pay_orders_reconciliation_status_known"),
        ),
        sa.CheckConstraint(
            "settlement_mode IS NULL OR settlement_mode IN ('l1', 'tn10_sandbox')",
            name=op.f("ck_pay_orders_settlement_mode_known"),
        ),
        sa.CheckConstraint("gross_sompi > 0", name=op.f("ck_pay_orders_gross_positive")),
        sa.CheckConstraint("platform_fee_sompi BETWEEN 0 AND gross_sompi", name=op.f("ck_pay_orders_fee_within_gross")),
        sa.CheckConstraint(
            "net_settlement_sompi = gross_sompi - platform_fee_sompi", name=op.f("ck_pay_orders_net_is_gross_minus_fee")
        ),
        sa.CheckConstraint(
            "refunded_sompi BETWEEN 0 AND gross_sompi", name=op.f("ck_pay_orders_refunded_within_gross")
        ),
        sa.CheckConstraint(
            "refunded_usd >= 0 AND refunded_usd <= amount_usd", name=op.f("ck_pay_orders_refunded_usd_within_gross")
        ),
        sa.CheckConstraint("refund_count >= 0", name=op.f("ck_pay_orders_refund_count_not_negative")),
        sa.ForeignKeyConstraint(
            ["merchant_id"], ["merchants.id"], name=op.f("fk_pay_orders_merchant_id_merchants"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pay_orders")),
    )
    op.create_index("ix_pay_orders_session_id", "pay_orders", ["session_id"], unique=True)
    op.create_index("ix_pay_orders_receipt_id", "pay_orders", ["receipt_id"], unique=True)
    op.create_index(
        "ix_pay_orders_kas_tx_id",
        "pay_orders",
        ["kas_tx_id"],
        unique=True,
        postgresql_where=sa.text("kas_tx_id IS NOT NULL"),
    )
    op.create_index("ix_pay_orders_merchant_id", "pay_orders", ["merchant_id"])
    op.create_index("ix_pay_orders_merchant_created", "pay_orders", ["merchant_id", "created_at"])
    op.create_index("ix_pay_orders_order_id", "pay_orders", ["order_id"])
    op.create_index("ix_pay_orders_reconciliation_status", "pay_orders", ["reconciliation_status"])
    op.create_index("ix_pay_orders_created_at", "pay_orders", ["created_at"])

    op.create_table(
        "pay_refunds",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("refund_id", sa.String(length=40), nullable=False),
        sa.Column("pay_order_id", sa.UUID(), nullable=False),
        sa.Column("merchant_id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="awaiting_payout", nullable=False),
        sa.Column("asset", sa.String(length=8), nullable=False),
        sa.Column("chain", sa.String(length=16), nullable=False),
        sa.Column("refund_sompi", sa.BigInteger(), nullable=False),
        sa.Column("refund_usd", sa.Numeric(18, 2), nullable=False),
        sa.Column("recipient_address", sa.String(length=128), nullable=False),
        sa.Column("payout_uri", sa.Text(), nullable=False),
        sa.Column("memo", sa.String(length=80), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("created_at_daa", sa.BigInteger(), nullable=True),
        sa.Column("tx_hash", sa.String(length=128), nullable=True),
        sa.Column("settlement_mode", sa.String(length=16), nullable=True),
        sa.Column("refund_receipt", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            "status IN ('awaiting_payout', 'completed')", name=op.f("ck_pay_refunds_status_known")
        ),
        sa.CheckConstraint("asset IN ('KAS', 'USDC', 'USDT')", name=op.f("ck_pay_refunds_asset_known")),
        sa.CheckConstraint(
            "settlement_mode IS NULL OR settlement_mode IN ('l1', 'tn10_sandbox')",
            name=op.f("ck_pay_refunds_settlement_mode_known"),
        ),
        sa.CheckConstraint("refund_sompi > 0", name=op.f("ck_pay_refunds_refund_sompi_positive")),
        sa.CheckConstraint("refund_usd >= 0", name=op.f("ck_pay_refunds_refund_usd_not_negative")),
        sa.CheckConstraint(
            "(status = 'completed') = (completed_at IS NOT NULL AND tx_hash IS NOT NULL)",
            name=op.f("ck_pay_refunds_completed_has_payout"),
        ),
        sa.ForeignKeyConstraint(
            ["pay_order_id"], ["pay_orders.id"], name=op.f("fk_pay_refunds_pay_order_id_pay_orders"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id"], ["merchants.id"], name=op.f("fk_pay_refunds_merchant_id_merchants"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pay_refunds")),
    )
    op.create_index("ix_pay_refunds_refund_id", "pay_refunds", ["refund_id"], unique=True)
    op.create_index(
        "ix_pay_refunds_tx_hash", "pay_refunds", ["tx_hash"], unique=True, postgresql_where=sa.text("tx_hash IS NOT NULL")
    )
    op.create_index("ix_pay_refunds_pay_order_id", "pay_refunds", ["pay_order_id"])
    op.create_index("ix_pay_refunds_merchant_created", "pay_refunds", ["merchant_id", "created_at"])
    _event_check((*_OLD_EVENTS, *_PAY_EVENTS, _TEST_EVENT))


def downgrade() -> None:
    # Guarded like 0014: never silently drop a merchant's books or its pay.* subscriptions.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pay_orders) "
        f"OR EXISTS (SELECT 1 FROM webhook_events WHERE event_type IN ({_sql(_PAY_EVENTS)})) "
        "OR EXISTS (SELECT 1 FROM webhooks WHERE event_types && "
        f"ARRAY[{_sql(_PAY_EVENTS)}]::varchar[]) THEN "
        "RAISE EXCEPTION 'pay orders or pay webhooks exist; export them before downgrading below 0021_pay_orders_refunds'; "
        "END IF; END $$"
    )
    _event_check((*_OLD_EVENTS, _TEST_EVENT))
    op.drop_table("pay_refunds")
    op.drop_table("pay_orders")
