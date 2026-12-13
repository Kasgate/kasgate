"""Add nullable contact_handle (e.g. X @handle) to merchants for optional onboarding contact.

Revision ID: 0025_merchant_contact_handle
Revises: 0024_endpoints_unlisted_default
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025_merchant_contact_handle"
down_revision: str | None = "0024_endpoints_unlisted_default"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("merchants", sa.Column("contact_handle", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("merchants", "contact_handle")
