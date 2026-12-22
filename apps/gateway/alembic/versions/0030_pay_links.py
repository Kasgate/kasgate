"""Shareable no-code KasGate Pay payment links (pay_links) and pay_orders.pay_link_id; Pay v2 webhook event names.

Revision ID: 0030_pay_links
Revises: 0029_stablecoin_base_usdt_rail
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030_pay_links"
down_revision: str | None = "0029_stablecoin_base_usdt_rail"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_EVENT_CHECK = "ck_webhook_events_event_type_known"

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
    "pay.kas_confirmed",
    "pay.stablecoin_settled",
    "pay.reconciled",
    "pay.refund_created",
    "pay.refund_completed",
)
_V2_EVENTS = ("payment.detected", "payment.confirmed", "settlement.completed", "payment.expired")
_TEST_EVENT = "webhook.test"


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _event_check(values: Sequence[str]) -> None:
    op.drop_constraint(op.f(_EVENT_CHECK), "webhook_events", type_="check")
    op.create_check_constraint(op.f(_EVENT_CHECK), "webhook_events", f"event_type IN ({_sql(values)})")


def upgrade() -> None:
    op.create_table(
        "pay_links",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("merchant_id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("amount_mode", sa.String(length=8), nullable=False),
        sa.Column("fiat_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("min_fiat_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("max_fiat_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("fiat_currency", sa.String(length=8), server_default="USD", nullable=False),
        sa.Column("settlement_asset", sa.String(length=8), server_default="KAS", nullable=False),
        sa.Column("reusable", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_session_id", sa.String(length=40), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["merchant_id"], ["merchants.id"], name=op.f("fk_pay_links_merchant_id_merchants"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pay_links")),
        sa.CheckConstraint("slug ~ '^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$'", name=op.f("ck_pay_links_slug_format")),
        sa.CheckConstraint("length(btrim(title)) > 0", name=op.f("ck_pay_links_title_not_empty")),
        sa.CheckConstraint("amount_mode IN ('fixed', 'custom')", name=op.f("ck_pay_links_amount_mode_known")),
        sa.CheckConstraint(
            "settlement_asset IN ('KAS', 'USDC', 'USDT')", name=op.f("ck_pay_links_settlement_asset_known")
        ),
        sa.CheckConstraint(
            "(amount_mode = 'fixed' AND fiat_amount IS NOT NULL AND fiat_amount > 0)"
            " OR (amount_mode = 'custom' AND fiat_amount IS NULL)",
            name=op.f("ck_pay_links_fixed_has_amount"),
        ),
        sa.CheckConstraint(
            "amount_mode = 'custom' OR (min_fiat_amount IS NULL AND max_fiat_amount IS NULL)",
            name=op.f("ck_pay_links_bounds_custom_only"),
        ),
        sa.CheckConstraint(
            "(min_fiat_amount IS NULL OR min_fiat_amount > 0) AND (max_fiat_amount IS NULL OR max_fiat_amount > 0)",
            name=op.f("ck_pay_links_bounds_positive"),
        ),
        sa.CheckConstraint(
            "min_fiat_amount IS NULL OR max_fiat_amount IS NULL OR min_fiat_amount <= max_fiat_amount",
            name=op.f("ck_pay_links_bounds_ordered"),
        ),
    )
    op.create_index(op.f("ix_pay_links_slug"), "pay_links", ["slug"], unique=True)
    op.create_index(op.f("ix_pay_links_merchant_id"), "pay_links", ["merchant_id"])
    op.create_index("ix_pay_links_merchant_created", "pay_links", ["merchant_id", "created_at"])

    op.add_column("pay_orders", sa.Column("pay_link_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f("fk_pay_orders_pay_link_id_pay_links"),
        "pay_orders",
        "pay_links",
        ["pay_link_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_pay_orders_pay_link_id"), "pay_orders", ["pay_link_id"])

    _event_check((*_OLD_EVENTS, *_V2_EVENTS, _TEST_EVENT))


def downgrade() -> None:
    op.execute(
        "DELETE FROM webhook_deliveries WHERE event_pk IN (SELECT id FROM webhook_events WHERE event_type IN "
        "('payment.detected', 'payment.confirmed', 'settlement.completed', 'payment.expired'))"
    )
    op.execute(
        "DELETE FROM webhook_events WHERE event_type IN "
        "('payment.detected', 'payment.confirmed', 'settlement.completed', 'payment.expired')"
    )
    op.execute(
        "UPDATE webhooks SET event_types = ARRAY(SELECT elem FROM unnest(event_types) AS elem WHERE elem NOT IN "
        "('payment.detected', 'payment.confirmed', 'settlement.completed', 'payment.expired'))"
    )
    op.execute("DELETE FROM webhooks WHERE cardinality(event_types) = 0")
    _event_check((*_OLD_EVENTS, _TEST_EVENT))
    op.drop_index(op.f("ix_pay_orders_pay_link_id"), table_name="pay_orders")
    op.drop_constraint(op.f("fk_pay_orders_pay_link_id_pay_links"), "pay_orders", type_="foreignkey")
    op.drop_column("pay_orders", "pay_link_id")
    op.drop_index("ix_pay_links_merchant_created", table_name="pay_links")
    op.drop_index(op.f("ix_pay_links_merchant_id"), table_name="pay_links")
    op.drop_index(op.f("ix_pay_links_slug"), table_name="pay_links")
    op.drop_table("pay_links")
