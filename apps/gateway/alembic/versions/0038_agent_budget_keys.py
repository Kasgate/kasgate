"""Scoped agent budget keys (agent_budget_keys) and prepaid ledger kinds for agent budget spend.

Revision ID: 0038_agent_budget_keys
Revises: 0037_l1_webhooks
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0038_agent_budget_keys"
down_revision: str | Sequence[str] | None = "0037_l1_webhooks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "agent_budget_keys"
STATUSES = ("active", "revoked", "expired")

LEDGER_TABLE = "prepaid_ledger_entries"
LEDGER_KIND_CHECK = "ck_prepaid_ledger_entries_kind_known"
OLD_LEDGER_KINDS_SQL = "kind IN ('refund', 'expiry', 'failed_delivery_credit', 'l1_webhook_debit')"
NEW_LEDGER_KINDS_SQL = (
    "kind IN ('refund', 'expiry', 'failed_delivery_credit', 'l1_webhook_debit', "
    "'agent_budget_debit', 'agent_budget_refund')"
)


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _json_type() -> sa.JSON:
    return sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def _replace_ledger_kinds(condition: str) -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(LEDGER_TABLE) as batch_op:
            batch_op.drop_constraint(op.f(LEDGER_KIND_CHECK), type_="check")
            batch_op.create_check_constraint(op.f(LEDGER_KIND_CHECK), condition)
        return
    op.drop_constraint(op.f(LEDGER_KIND_CHECK), LEDGER_TABLE, type_="check")
    op.create_check_constraint(op.f(LEDGER_KIND_CHECK), LEDGER_TABLE, condition)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("key_prefix", sa.String(length=16), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("max_per_call_sompi", sa.BigInteger(), nullable=False),
        sa.Column("daily_limit_sompi", sa.BigInteger(), nullable=False),
        sa.Column("total_limit_sompi", sa.BigInteger(), nullable=False),
        sa.Column("spent_today_sompi", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("spent_today_date", sa.String(length=10), nullable=False),
        sa.Column("spent_total_sompi", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("allowed_endpoint_slugs", _json_type(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_budget_keys")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["merchants.id"],
            name=op.f("fk_agent_budget_keys_merchant_id_merchants"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            f"status IN ({_sql(STATUSES)})",
            name=op.f("ck_agent_budget_keys_status_known"),
        ),
        sa.CheckConstraint(
            "max_per_call_sompi > 0 AND daily_limit_sompi > 0 AND total_limit_sompi > 0",
            name=op.f("ck_agent_budget_keys_caps_positive"),
        ),
        sa.CheckConstraint(
            "max_per_call_sompi <= daily_limit_sompi AND daily_limit_sompi <= total_limit_sompi",
            name=op.f("ck_agent_budget_keys_caps_ordered"),
        ),
        sa.CheckConstraint(
            "spent_today_sompi >= 0 AND spent_total_sompi >= 0",
            name=op.f("ck_agent_budget_keys_spend_nonneg"),
        ),
    )
    op.create_index("ix_agent_budget_keys_key_hash", TABLE, ["key_hash"], unique=True)
    op.create_index("ix_agent_budget_keys_merchant_id_status", TABLE, ["merchant_id", "status"])
    op.create_index("ix_agent_budget_keys_merchant_created", TABLE, ["merchant_id", "created_at"])

    _replace_ledger_kinds(NEW_LEDGER_KINDS_SQL)


def downgrade() -> None:
    op.execute("DELETE FROM prepaid_ledger_entries WHERE kind IN ('agent_budget_debit', 'agent_budget_refund')")
    _replace_ledger_kinds(OLD_LEDGER_KINDS_SQL)
    op.drop_index("ix_agent_budget_keys_merchant_created", table_name=TABLE)
    op.drop_index("ix_agent_budget_keys_merchant_id_status", table_name=TABLE)
    op.drop_index("ix_agent_budget_keys_key_hash", table_name=TABLE)
    op.drop_table(TABLE)
