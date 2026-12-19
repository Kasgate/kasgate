"""Allow bnb:usdt and solana:usdt in stablecoin_settlements.rail check constraint.

Revision ID: 0028_stablecoin_bnb_solana_rails
Revises: 0027_stablecoin_rate_id_length
Create Date: 2026-12-19
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0028_stablecoin_bnb_solana_rails"
down_revision: str | None = "0027_stablecoin_rate_id_length"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "stablecoin_settlements"
_CONSTRAINT = "ck_stablecoin_settlements_rail_known"


def upgrade() -> None:
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        _TABLE,
        "rail IN ('base:usdc', 'bnb:usdt', 'solana:usdt', 'tron:usdt')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        _TABLE,
        "rail IN ('base:usdc', 'tron:usdt')",
    )
