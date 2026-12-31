"""Add agent listings alongside existing API listings.

Revision ID: 0040_agent_listing_type
Revises: 0039_gatekeeper_onboarding
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0040_agent_listing_type"
down_revision: str | None = "0039_gatekeeper_onboarding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("endpoints", sa.Column("listing_type", sa.String(10), nullable=False, server_default="api"))
    op.add_column("endpoints", sa.Column("agent_details", postgresql.JSONB(none_as_null=True), nullable=True))
    op.create_check_constraint(
        op.f("ck_endpoints_listing_type_consistent"),
        "endpoints",
        "(listing_type = 'api' AND agent_details IS NULL) OR (listing_type = 'agent' AND agent_details IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_endpoints_listing_type_consistent"), "endpoints", type_="check")
    op.drop_column("endpoints", "agent_details")
    op.drop_column("endpoints", "listing_type")
