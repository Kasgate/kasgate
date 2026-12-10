"""Private 402 endpoint columns and channels.private_hd_index (kasgate-private-402-v1, Phase 4A PR 2).

Revision ID: 0018_private_402
Revises: 0017_channel_price_sompi
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018_private_402"
down_revision: str | None = "0017_channel_price_sompi"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRIVATE_HD_INDEX_MAX = 2**31 - 1


def upgrade() -> None:
    op.add_column(
        "endpoints",
        sa.Column("private_402_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("endpoints", sa.Column("private_pubkey", sa.Text(), nullable=True))
    op.add_column("endpoints", sa.Column("private_hd_xpub", sa.Text(), nullable=True))
    op.add_column(
        "endpoints",
        sa.Column("private_hd_next_index", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.create_check_constraint(
        op.f("ck_endpoints_private_402_keys"),
        "endpoints",
        "NOT private_402_enabled OR (private_pubkey IS NOT NULL AND private_hd_xpub IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_endpoints_private_pubkey_hex"),
        "endpoints",
        "private_pubkey IS NULL OR private_pubkey ~ '^[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        op.f("ck_endpoints_private_hd_next_index"),
        "endpoints",
        f"private_hd_next_index BETWEEN 0 AND {PRIVATE_HD_INDEX_MAX + 1}",
    )
    op.add_column("channels", sa.Column("private_hd_index", sa.BigInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_channels_private_hd_index"),
        "channels",
        f"private_hd_index IS NULL OR private_hd_index BETWEEN 0 AND {PRIVATE_HD_INDEX_MAX}",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_channels_private_hd_index"), "channels", type_="check")
    op.drop_column("channels", "private_hd_index")
    op.drop_constraint(op.f("ck_endpoints_private_hd_next_index"), "endpoints", type_="check")
    op.drop_constraint(op.f("ck_endpoints_private_pubkey_hex"), "endpoints", type_="check")
    op.drop_constraint(op.f("ck_endpoints_private_402_keys"), "endpoints", type_="check")
    op.drop_column("endpoints", "private_hd_next_index")
    op.drop_column("endpoints", "private_hd_xpub")
    op.drop_column("endpoints", "private_pubkey")
    op.drop_column("endpoints", "private_402_enabled")
