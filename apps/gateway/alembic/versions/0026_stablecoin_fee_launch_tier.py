"""Allow a zero protocol fee on stablecoin settlements (KasGate Pay 0% launch tier: no fee output).

PLATFORM_FEE_BPS=0 settles a stablecoin checkout with ONE output (the swap input) and no treasury output, so
`protocol_fee_sompi` may now be 0. The swap input stays strictly positive and the total is still the sum.

Revision ID: 0026_stablecoin_fee_launch_tier
Revises: 0025_merchant_contact_handle
Create Date: 2026-12-17
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0026_stablecoin_fee_launch_tier"
down_revision: str | None = "0025_merchant_contact_handle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "stablecoin_settlements"
_NAME = "ck_stablecoin_settlements_outputs_positive"


def upgrade() -> None:
    op.drop_constraint(op.f(_NAME), _TABLE, type_="check")
    op.create_check_constraint(op.f(_NAME), _TABLE, "swap_input_sompi > 0 AND protocol_fee_sompi >= 0")


def downgrade() -> None:
    # Refuses (constraint violation) while a zero-fee settlement exists; that row must be handled first.
    op.drop_constraint(op.f(_NAME), _TABLE, type_="check")
    op.create_check_constraint(op.f(_NAME), _TABLE, "swap_input_sompi > 0 AND protocol_fee_sompi > 0")
