"""Counter-mode POS staff PINs (pos_staff_pins) for read-only staff unlock tokens.

Revision ID: 0031_pos_staff_pins
Revises: 0030_pay_links
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031_pos_staff_pins"
down_revision: str | None = "0030_pay_links"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pos_staff_pins",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("merchant_id", sa.UUID(), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("pin_hash", sa.String(length=256), nullable=False),
        sa.Column("pin_lookup_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["merchant_id"], ["merchants.id"], name=op.f("fk_pos_staff_pins_merchant_id_merchants"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pos_staff_pins")),
        sa.CheckConstraint("length(btrim(label)) > 0", name=op.f("ck_pos_staff_pins_label_not_empty")),
    )
    op.create_index(op.f("ix_pos_staff_pins_merchant_id"), "pos_staff_pins", ["merchant_id"])
    op.create_index("ix_pos_staff_pins_merchant_active", "pos_staff_pins", ["merchant_id", "is_active"])
    op.create_index(
        "uq_pos_staff_pins_merchant_lookup_active",
        "pos_staff_pins",
        ["merchant_id", "pin_lookup_hash"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )


def downgrade() -> None:
    op.drop_index("uq_pos_staff_pins_merchant_lookup_active", table_name="pos_staff_pins")
    op.drop_index("ix_pos_staff_pins_merchant_active", table_name="pos_staff_pins")
    op.drop_index(op.f("ix_pos_staff_pins_merchant_id"), table_name="pos_staff_pins")
    op.drop_table("pos_staff_pins")
