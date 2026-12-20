"""Allow base:usdt in stablecoin_settlements.rail check constraint.

Revision ID: 0029_stablecoin_base_usdt_rail
Revises: 0028_stablecoin_bnb_solana_rails
Create Date: 2026-12-20
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0029_stablecoin_base_usdt_rail"
down_revision: str | None = "0028_stablecoin_bnb_solana_rails"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "stablecoin_settlements"
_CONSTRAINT = "ck_stablecoin_settlements_rail_known"


def upgrade() -> None:
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        _TABLE,
        "rail IN ('base:usdc', 'base:usdt', 'bnb:usdt', 'solana:usdt', 'tron:usdt')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        _TABLE,
        "rail IN ('base:usdc', 'bnb:usdt', 'solana:usdt', 'tron:usdt')",
    )
