"""Capture the KAS/USD rate when a Pay refund completes.

Revision ID: 0042_refund_kas_usd_rate
Revises: 0041_agent_listing_type
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0042_refund_kas_usd_rate"
down_revision: str | None = "0041_agent_listing_type"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("pay_refunds", sa.Column("refund_kas_usd_rate", sa.Numeric(20, 8), nullable=True))


def downgrade() -> None:
    op.drop_column("pay_refunds", "refund_kas_usd_rate")
