"""Seller reputation (kasgate-reputation-v1): the seller_reputation table.

Revision ID: 0012_seller_reputation
Revises: 0011_metered_pricing
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_seller_reputation"
down_revision: str | None = "0011_metered_pricing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "seller_reputation",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seller_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("endpoint_slug", sa.String(length=64), nullable=True),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("success_rate", sa.Float(), nullable=True),
        sa.Column("counted_calls_30d", sa.Integer(), nullable=False),
        sa.Column("distinct_payers_30d", sa.Integer(), nullable=False),
        sa.Column("tenure_days", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("score IS NULL OR score BETWEEN 0 AND 100", name=op.f("ck_seller_reputation_score_range")),
        sa.ForeignKeyConstraint(
            ["seller_id"], ["merchants.id"], name=op.f("fk_seller_reputation_seller_id_merchants"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_seller_reputation")),
    )
    op.create_index("ix_seller_reputation_seller_id", "seller_reputation", ["seller_id"])
    op.create_index("ix_seller_reputation_endpoint_slug", "seller_reputation", ["endpoint_slug"])
    op.create_index(
        "uq_seller_reputation_seller_endpoint", "seller_reputation", ["seller_id", "endpoint_slug"], unique=True
    )
    op.create_index(
        "uq_seller_reputation_seller_level",
        "seller_reputation",
        ["seller_id"],
        unique=True,
        postgresql_where=sa.text("endpoint_slug IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_seller_reputation_seller_level", table_name="seller_reputation")
    op.drop_index("uq_seller_reputation_seller_endpoint", table_name="seller_reputation")
    op.drop_index("ix_seller_reputation_endpoint_slug", table_name="seller_reputation")
    op.drop_index("ix_seller_reputation_seller_id", table_name="seller_reputation")
    op.drop_table("seller_reputation")
