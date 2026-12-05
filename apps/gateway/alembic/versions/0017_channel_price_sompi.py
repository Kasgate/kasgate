"""Optional endpoints.channel_price_sompi (KasRelay P3 c2).

Revision ID: 0017_channel_price_sompi
Revises: 0016_statement_indexes
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_channel_price_sompi"
down_revision: str | None = "0016_statement_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("endpoints", sa.Column("channel_price_sompi", sa.BigInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_endpoints_channel_price_sompi"),
        "endpoints",
        "channel_price_sompi IS NULL OR channel_price_sompi >= 1",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_endpoints_channel_price_sompi"), "endpoints", type_="check")
    op.drop_column("endpoints", "channel_price_sompi")
