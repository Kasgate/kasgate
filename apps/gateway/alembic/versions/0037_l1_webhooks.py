"""Real-time Kaspa L1 webhook subscriptions and deliveries (l1_webhook_subscriptions, l1_webhook_deliveries).

Revision ID: 0037_l1_webhooks
Revises: 0036_merchant_showcase
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0037_l1_webhooks"
down_revision: str | Sequence[str] | None = "0036_merchant_showcase"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SUBS_TABLE = "l1_webhook_subscriptions"
DELIVERIES_TABLE = "l1_webhook_deliveries"
SUB_STATUSES = ("active", "paused", "disabled")
BILLING_MODES = ("prepaid", "402")
DELIVERY_STATUSES = ("pending", "delivered", "failed", "dead")


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _json_type() -> sa.JSON:
    return sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        SUBS_TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("address", sa.String(length=128), nullable=False),
        sa.Column("target_url", sa.String(length=500), nullable=False),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("events", _json_type(), nullable=False),
        sa.Column("min_confirmations", sa.Integer(), server_default="10", nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("last_utxo_snapshot", _json_type(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("billing_mode", sa.String(length=16), server_default="402", nullable=False),
        sa.Column("paid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deliveries_used", sa.Integer(), server_default="0", nullable=False),
        sa.Column("deliveries_quota", sa.Integer(), server_default="1000", nullable=False),
        sa.Column("payment_tx_id", sa.String(length=64), nullable=True),
        sa.Column("payment_nonce", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_l1_webhook_subscriptions")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["merchants.id"],
            name=op.f("fk_l1_webhook_subscriptions_merchant_id_merchants"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("payment_tx_id", name=op.f("uq_l1_webhook_subscriptions_payment_tx_id")),
        sa.UniqueConstraint("payment_nonce", name=op.f("uq_l1_webhook_subscriptions_payment_nonce")),
        sa.CheckConstraint(f"status IN ({_sql(SUB_STATUSES)})", name=op.f("ck_l1_webhook_subscriptions_status_known")),
        sa.CheckConstraint(
            f"billing_mode IN ({_sql(BILLING_MODES)})", name=op.f("ck_l1_webhook_subscriptions_billing_mode_known")
        ),
        sa.CheckConstraint(
            "min_confirmations >= 1 AND min_confirmations <= 1000",
            name=op.f("ck_l1_webhook_subscriptions_min_confirmations_range"),
        ),
        sa.CheckConstraint(
            "consecutive_failures >= 0",
            name=op.f("ck_l1_webhook_subscriptions_consecutive_failures_nonneg"),
        ),
        sa.CheckConstraint(
            "deliveries_used >= 0 AND deliveries_quota >= 0",
            name=op.f("ck_l1_webhook_subscriptions_quota_nonneg"),
        ),
        sa.CheckConstraint(
            "target_url LIKE 'https://%'",
            name=op.f("ck_l1_webhook_subscriptions_target_url_https"),
        ),
    )
    op.create_index(
        "ix_l1_webhook_subscriptions_status_paid_until",
        SUBS_TABLE,
        ["status", "paid_until"],
    )

    # Prepaid debits for L1 webhook subscriptions are recorded in the prepaid ledger (direction debit).
    _replace_ledger_kinds(NEW_LEDGER_KINDS_SQL)
    op.create_index(
        "ix_l1_webhook_subscriptions_merchant_status",
        SUBS_TABLE,
        ["merchant_id", "status"],
    )

    op.create_table(
        DELIVERIES_TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subscription_id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.String(length=160), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("payload_json", _json_type(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_http_status", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_l1_webhook_deliveries")),
        sa.ForeignKeyConstraint(
            ["subscription_id"],
            ["l1_webhook_subscriptions.id"],
            name=op.f("fk_l1_webhook_deliveries_subscription_id_l1_webhook_subscriptions"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "subscription_id",
            "event_id",
            name=op.f("uq_l1_webhook_deliveries_subscription_id_event_id"),
        ),
        sa.CheckConstraint(
            f"status IN ({_sql(DELIVERY_STATUSES)})",
            name=op.f("ck_l1_webhook_deliveries_status_known"),
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name=op.f("ck_l1_webhook_deliveries_attempts_nonneg"),
        ),
    )
    op.create_index(
        "ix_l1_webhook_deliveries_status_next_attempt",
        DELIVERIES_TABLE,
        ["status", "next_attempt_at"],
    )
    op.create_index(
        "ix_l1_webhook_deliveries_sub_created",
        DELIVERIES_TABLE,
        ["subscription_id", "created_at"],
    )


LEDGER_TABLE = "prepaid_ledger_entries"
LEDGER_KIND_CHECK = "ck_prepaid_ledger_entries_kind_known"
OLD_LEDGER_KINDS_SQL = "kind IN ('refund', 'expiry', 'failed_delivery_credit')"
NEW_LEDGER_KINDS_SQL = "kind IN ('refund', 'expiry', 'failed_delivery_credit', 'l1_webhook_debit')"


def _replace_ledger_kinds(condition: str) -> None:
    op.drop_constraint(op.f(LEDGER_KIND_CHECK), LEDGER_TABLE, type_="check")
    op.create_check_constraint(op.f(LEDGER_KIND_CHECK), LEDGER_TABLE, condition)


def downgrade() -> None:
    op.execute("DELETE FROM prepaid_ledger_entries WHERE kind = 'l1_webhook_debit'")
    _replace_ledger_kinds(OLD_LEDGER_KINDS_SQL)
    op.drop_index("ix_l1_webhook_deliveries_sub_created", table_name=DELIVERIES_TABLE)
    op.drop_index("ix_l1_webhook_deliveries_status_next_attempt", table_name=DELIVERIES_TABLE)
    op.drop_table(DELIVERIES_TABLE)
    op.drop_index("ix_l1_webhook_subscriptions_merchant_status", table_name=SUBS_TABLE)
    op.drop_index("ix_l1_webhook_subscriptions_status_paid_until", table_name=SUBS_TABLE)
    op.drop_table(SUBS_TABLE)
