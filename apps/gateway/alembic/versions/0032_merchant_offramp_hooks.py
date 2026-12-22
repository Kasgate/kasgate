"""Add merchant_offramp_configs table for KasGate Pay v2 Phase C off-ramp partner hooks.

Revision ID: 0032_merchant_offramp_hooks
Revises: 0031_pos_staff_pins
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0032_merchant_offramp_hooks"
down_revision: str | Sequence[str] | None = "0031_pos_staff_pins"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "merchant_offramp_configs",
        sa.Column(
            "merchant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "merchants.id",
                name="fk_merchant_offramp_configs_merchant_id_merchants",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("webhook_url", sa.String(length=512), nullable=True),
        sa.Column(
            "auto_trigger_events",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("""'["settlement.completed"]'::jsonb"""),
        ),
        sa.Column("min_usd", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("merchant_id", name="pk_merchant_offramp_configs"),
        sa.CheckConstraint(
            "min_usd IS NULL OR min_usd >= 0",
            name="min_usd_non_negative",
        ),
    )


def downgrade() -> None:
    op.drop_table("merchant_offramp_configs")
