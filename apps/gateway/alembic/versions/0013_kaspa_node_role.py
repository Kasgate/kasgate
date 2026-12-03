"""Widen the endpoint agent role check constraint with `kaspa-node` (constraint only, no new table).

Revision ID: 0013_kaspa_node_role
Revises: 0012_seller_reputation
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013_kaspa_node_role"
down_revision: str | None = "0012_seller_reputation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BASE = "'research', 'finance', 'coding', 'media', 'scraping', 'data', 'agent-worker'"


def _replace(roles: str) -> None:
    op.drop_constraint(op.f("ck_endpoints_agent_roles_known"), "endpoints", type_="check")
    op.create_check_constraint(
        op.f("ck_endpoints_agent_roles_known"), "endpoints", f"agent_roles <@ ARRAY[{roles}]::varchar[]"
    )


def upgrade() -> None:
    _replace(f"{_BASE}, 'kaspa-node'")


def downgrade() -> None:
    op.execute("UPDATE endpoints SET agent_roles = array_remove(agent_roles, 'kaspa-node')")
    _replace(_BASE)
