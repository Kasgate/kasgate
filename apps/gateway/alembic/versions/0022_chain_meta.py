"""Chain marker (Wave 4A): single-row chain_meta naming the Kaspa network this database belongs to.

The gateway writes (1, KASPA_NETWORK) on its first boot and asserts it on every boot (app/chain_guard.py), so a
mainnet gateway can never run against a testnet-10 database or the reverse. The row is not seeded here: the network is
a runtime setting. The downgrade drops the marker only (it holds no merchant data).

Revision ID: 0022_chain_meta
Revises: 0021_pay_orders_refunds
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022_chain_meta"
down_revision: str | None = "0021_pay_orders_refunds"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chain_meta",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("network", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_chain_meta_single_row")),
        sa.CheckConstraint("network <> ''", name=op.f("ck_chain_meta_network_not_empty")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chain_meta")),
    )


def downgrade() -> None:
    op.drop_table("chain_meta")
