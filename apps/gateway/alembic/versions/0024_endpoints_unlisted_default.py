"""Default newly created endpoints to unlisted in the public catalog.

Revision ID: 0024_endpoints_unlisted_default
Revises: 0023_stablecoin_settlements
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_endpoints_unlisted_default"
down_revision: str | None = "0023_stablecoin_settlements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "endpoints",
        "is_public_listed",
        existing_type=sa.Boolean(),
        nullable=False,
        server_default=sa.text("false"),
    )


def downgrade() -> None:
    op.alter_column(
        "endpoints",
        "is_public_listed",
        existing_type=sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )
