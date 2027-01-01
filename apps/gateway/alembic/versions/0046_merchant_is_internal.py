"""Add merchants.is_internal for internal or test merchants excluded from stats.

Revision ID: 0046_merchant_is_internal
Revises: 0045_ron_filing_currency
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0046_merchant_is_internal"
down_revision: str | None = "0045_ron_filing_currency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "merchants",
        sa.Column("is_internal", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("merchants", "is_internal")
