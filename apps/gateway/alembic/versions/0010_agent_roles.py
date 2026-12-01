"""Endpoint agent roles: capability tags with a GIN index, a category index, and tagged demo endpoints.

Revision ID: 0010_agent_roles
Revises: 0009_failed_delivery_credits
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010_agent_roles"
down_revision: str | None = "0009_failed_delivery_credits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "endpoints",
        sa.Column(
            "agent_roles",
            postgresql.ARRAY(sa.String(length=20)),
            nullable=False,
            server_default="{}",
        ),
    )
    op.create_check_constraint(
        op.f("ck_endpoints_agent_roles_known"),
        "endpoints",
        "agent_roles <@ ARRAY['research', 'finance', 'coding', 'media', 'scraping', 'data', 'agent-worker']"
        "::varchar[]",
    )
    op.create_index("ix_endpoints_category", "endpoints", ["category"], unique=False)
    op.create_index("ix_endpoints_agent_roles", "endpoints", ["agent_roles"], unique=False, postgresql_using="gin")
    op.execute(
        "UPDATE endpoints SET agent_roles = ARRAY['data', 'coding']::varchar[] WHERE slug = 'demo-httpbin'"
    )


def downgrade() -> None:
    op.drop_index("ix_endpoints_agent_roles", table_name="endpoints", postgresql_using="gin")
    op.drop_index("ix_endpoints_category", table_name="endpoints")
    op.drop_constraint(op.f("ck_endpoints_agent_roles_known"), "endpoints", type_="check")
    op.drop_column("endpoints", "agent_roles")
