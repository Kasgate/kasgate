"""Pricing abuse resistance: endpoint transparency columns, price history, and receipt-backed disputes.

Revision ID: 0034_pricing_abuse_resistance
Revises: 0033_walletless_onboarding
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0034_pricing_abuse_resistance"
down_revision: str | Sequence[str] | None = "0033_walletless_onboarding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("endpoints", sa.Column("price_updated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("endpoints", sa.Column("previous_price_sompi", sa.BigInteger(), nullable=True))
    op.add_column(
        "endpoints",
        sa.Column("price_spike_warning", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("endpoints", sa.Column("circuit_broken_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "endpoints",
        sa.Column("reputation_score", sa.Integer(), nullable=False, server_default=sa.text("100")),
    )
    op.create_check_constraint(
        "ck_endpoints_reputation_score_range",
        "endpoints",
        "reputation_score >= 0 AND reputation_score <= 100",
    )

    op.create_table(
        "endpoint_price_history",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "endpoint_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("endpoints.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("old_price_sompi", sa.BigInteger(), nullable=False),
        sa.Column("new_price_sompi", sa.BigInteger(), nullable=False),
        sa.Column("pct_change_bps", sa.Integer(), nullable=False),
        sa.Column("spike_flagged", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_endpoint_price_history_endpoint_id", "endpoint_price_history", ["endpoint_id"])
    op.create_index(
        "ix_endpoint_price_history_endpoint_created",
        "endpoint_price_history",
        ["endpoint_id", "created_at"],
    )

    op.create_table(
        "endpoint_disputes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "endpoint_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("endpoints.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("receipt_id", sa.String(length=64), nullable=False),
        sa.Column("payment_id", sa.String(length=128), nullable=True),
        sa.Column("txid", sa.String(length=128), nullable=False),
        sa.Column("payer_key", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("receipt_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("receipt_id", name="uq_endpoint_disputes_receipt_id"),
        sa.UniqueConstraint("txid", name="uq_endpoint_disputes_txid"),
        sa.UniqueConstraint("payment_id", "txid", name="uq_endpoint_disputes_payment_txid"),
    )
    op.create_index("ix_endpoint_disputes_endpoint_id", "endpoint_disputes", ["endpoint_id"])
    op.create_index("ix_endpoint_disputes_payment_id", "endpoint_disputes", ["payment_id"])
    op.create_index("ix_endpoint_disputes_payer_key", "endpoint_disputes", ["payer_key"])
    op.create_index(
        "ix_endpoint_disputes_endpoint_created",
        "endpoint_disputes",
        ["endpoint_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_endpoint_disputes_endpoint_created", table_name="endpoint_disputes")
    op.drop_index("ix_endpoint_disputes_payer_key", table_name="endpoint_disputes")
    op.drop_index("ix_endpoint_disputes_payment_id", table_name="endpoint_disputes")
    op.drop_index("ix_endpoint_disputes_endpoint_id", table_name="endpoint_disputes")
    op.drop_table("endpoint_disputes")

    op.drop_index("ix_endpoint_price_history_endpoint_created", table_name="endpoint_price_history")
    op.drop_index("ix_endpoint_price_history_endpoint_id", table_name="endpoint_price_history")
    op.drop_table("endpoint_price_history")

    op.drop_constraint("ck_endpoints_reputation_score_range", "endpoints", type_="check")
    op.drop_column("endpoints", "reputation_score")
    op.drop_column("endpoints", "circuit_broken_until")
    op.drop_column("endpoints", "price_spike_warning")
    op.drop_column("endpoints", "previous_price_sompi")
    op.drop_column("endpoints", "price_updated_at")
