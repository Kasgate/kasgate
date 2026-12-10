"""settlements.private_hd_index and a unique per-endpoint channel index (kasgate-private-402-v1, Phase 4A PR 3).

The per-session HD index a private on-chain payment was bound to is stored with its settlement, so a redelivery
forwards the same X-KasGate-Private-Index. A channel's private_hd_index is unique per slug, so two channels can
never share a derived merchant key.

Revision ID: 0019_private_hd_addresses
Revises: 0018_private_402
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_private_hd_addresses"
down_revision: str | None = "0018_private_402"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRIVATE_HD_INDEX_MAX = 2**31 - 1


def upgrade() -> None:
    op.add_column("settlements", sa.Column("private_hd_index", sa.BigInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_settlements_private_hd_index"),
        "settlements",
        f"private_hd_index IS NULL OR private_hd_index BETWEEN 0 AND {PRIVATE_HD_INDEX_MAX}",
    )
    op.create_index(
        "uq_channels_slug_private_hd_index",
        "channels",
        ["slug", "private_hd_index"],
        unique=True,
        postgresql_where=sa.text("private_hd_index IS NOT NULL"),
    )


def downgrade() -> None:
    # Dropping settlements.private_hd_index loses the stored index, so redeliveries of settlements recorded
    # before the downgrade no longer forward X-KasGate-Private-Index.
    op.drop_index("uq_channels_slug_private_hd_index", table_name="channels")
    op.drop_constraint(op.f("ck_settlements_private_hd_index"), "settlements", type_="check")
    op.drop_column("settlements", "private_hd_index")
