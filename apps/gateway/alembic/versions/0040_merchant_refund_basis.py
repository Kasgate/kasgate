"""Merchant default refund basis (usd_value or kas_amount).

Revision ID: 0040_merchant_refund_basis
Revises: 0039_gatekeeper_onboarding
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040_merchant_refund_basis"
down_revision: str | Sequence[str] | None = "0039_gatekeeper_onboarding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "merchants",
        sa.Column("refund_basis_default", sa.String(length=16), nullable=False, server_default="kas_amount"),
    )
    op.create_check_constraint(
        op.f("ck_merchants_refund_basis_default_known"),
        "merchants",
        "refund_basis_default IN ('usd_value', 'kas_amount')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_merchants_refund_basis_default_known"), "merchants", type_="check")
    op.drop_column("merchants", "refund_basis_default")
