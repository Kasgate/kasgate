"""permanent record of every HD account xpub identity ever saved (kasgate-private-402-v1, Phase 4A PR 3).

An xpub that leaves its endpoint (cleared with PATCH null, or replaced) used to be free for another endpoint, or could
come back to its own endpoint after a reset, which restarted derivation at index 0 and reused addresses.
`private_hd_xpub_uses` records each decoded identity with the endpoint that saved it and is never pruned. Existing
stored xpubs are backfilled.

Revision ID: 0020_private_hd_xpub_uses
Revises: 0019_private_hd_addresses
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.private402 import hd_xpub_identity

revision: str = "0020_private_hd_xpub_uses"
down_revision: str | None = "0019_private_hd_addresses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    table = op.create_table(
        "private_hd_xpub_uses",
        sa.Column("identity", sa.LargeBinary(), nullable=False),
        sa.Column("endpoint_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["endpoint_id"],
            ["endpoints.id"],
            name=op.f("fk_private_hd_xpub_uses_endpoint_id_endpoints"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("identity", name=op.f("pk_private_hd_xpub_uses")),
    )
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, private_hd_xpub FROM endpoints WHERE private_hd_xpub IS NOT NULL ORDER BY created_at, id"
        )
    ).all()
    seen: set[bytes] = set()
    for endpoint_id, xpub in rows:
        try:
            identity = hd_xpub_identity(xpub)
        except ValueError:
            continue
        if identity in seen:
            continue
        seen.add(identity)
        bind.execute(table.insert().values(identity=identity, endpoint_id=endpoint_id))


def downgrade() -> None:
    # Dropping the record forgets xpubs that were cleared or replaced, so they could be saved again and restart at 0.
    op.drop_table("private_hd_xpub_uses")
