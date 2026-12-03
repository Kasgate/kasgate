"""Statement-query indexes on settlements.occurred and closed-channel updated_at.

Revision ID: 0016_statement_indexes
Revises: 0015_channels_open_index
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016_statement_indexes"
down_revision: str | None = "0015_channels_open_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX ix_settlements_merchant_occurred "
        "ON settlements (merchant_id, (COALESCE(settled_at, created_at))) "
        "WHERE status = 'settled'"
    )
    op.execute(
        "CREATE INDEX ix_channels_merchant_updated "
        "ON channels (merchant_id, updated_at) "
        "WHERE status IN ('closed', 'refunded') AND close_tx_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_channels_merchant_updated", table_name="channels")
    op.drop_index("ix_settlements_merchant_occurred", table_name="settlements")
