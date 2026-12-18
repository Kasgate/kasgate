"""Widen stablecoin_settlements.rate_id from VARCHAR(128) to VARCHAR(1024).

Live swap liquidity providers return opaque fixed-rate quote tokens longer than 128 characters (a 272-character
token was observed on a live fixed-rate reverse quote), so the stored quote token needs a wider column. Widening a
VARCHAR is a catalog-only change on PostgreSQL (no table rewrite). The downgrade narrows the column back and refuses
(value too long) while any stored token exceeds 128 characters.

Revision ID: 0027_stablecoin_rate_id_length
Revises: 0026_stablecoin_fee_launch_tier
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027_stablecoin_rate_id_length"
down_revision: str | None = "0026_stablecoin_fee_launch_tier"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "stablecoin_settlements"
_COLUMN = "rate_id"


def upgrade() -> None:
    op.alter_column(
        _TABLE,
        _COLUMN,
        existing_type=sa.String(length=128),
        type_=sa.String(length=1024),
        existing_nullable=False,
    )


def downgrade() -> None:
    # Refuses (value too long for type character varying(128)) while a stored quote token exceeds 128 characters.
    op.alter_column(
        _TABLE,
        _COLUMN,
        existing_type=sa.String(length=1024),
        type_=sa.String(length=128),
        existing_nullable=False,
    )
