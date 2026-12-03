"""Partial index of open channels for the watcher list_open_channels query.

Revision ID: 0015_channels_open_index
Revises: 0014_channels
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_channels_open_index"
down_revision: str | None = "0014_channels"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_channels_open",
        "channels",
        ["covenant_id"],
        unique=False,
        postgresql_where=sa.text("status = 'open'"),
    )


def downgrade() -> None:
    op.drop_index("ix_channels_open", table_name="channels")
