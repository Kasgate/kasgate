"""Metered pricing: pricing_mode, unit, price_per_unit_sompi, max_units_per_call on endpoints.

Revision ID: 0011_metered_pricing
Revises: 0010_agent_roles
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_metered_pricing"
down_revision: str | None = "0010_agent_roles"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("endpoints", sa.Column("pricing_mode", sa.String(length=10), nullable=False, server_default="flat"))
    op.add_column("endpoints", sa.Column("unit", sa.String(length=20), nullable=True))
    op.add_column("endpoints", sa.Column("price_per_unit_sompi", sa.BigInteger(), nullable=True))
    op.add_column("endpoints", sa.Column("max_units_per_call", sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f("ck_endpoints_pricing_mode_consistent"),
        "endpoints",
        "(pricing_mode = 'flat' AND unit IS NULL AND price_per_unit_sompi IS NULL "
        "AND max_units_per_call IS NULL) OR "
        "(pricing_mode = 'metered' AND unit IN ('request_kb', 'response_kb', 'second') "
        "AND price_per_unit_sompi > 0 AND max_units_per_call BETWEEN 1 AND 1000000 "
        "AND prepaid_only AND price_currency = 'KAS')",
    )
    op.create_index("ix_endpoints_pricing_mode", "endpoints", ["pricing_mode"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_endpoints_pricing_mode", table_name="endpoints")
    op.drop_constraint(op.f("ck_endpoints_pricing_mode_consistent"), "endpoints", type_="check")
    op.drop_column("endpoints", "max_units_per_call")
    op.drop_column("endpoints", "price_per_unit_sompi")
    op.drop_column("endpoints", "unit")
    op.drop_column("endpoints", "pricing_mode")
