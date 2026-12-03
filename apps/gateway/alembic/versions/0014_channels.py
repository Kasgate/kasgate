"""kasgate-channels-v1 (testnet-10): the `channels` table and the channel.* webhook event types.

Revision ID: 0014_channels
Revises: 0013_kaspa_node_role
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_channels"
down_revision: str | None = "0013_kaspa_node_role"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_EVENTS = (
    "payment.settled",
    "prepaid.deposit",
    "prepaid.debit",
    "trial.used",
    "endpoint.created",
    "endpoint.updated",
    "prepaid.refund.requested",
    "prepaid.refund.paid",
    "prepaid.refund.rejected",
    "prepaid.refund.cancelled",
    "prepaid.refund.payout_reverted",
    "prepaid.credit.expired",
    "prepaid.credit.failed_delivery",
    "prepaid.credit.failed_delivery_shortfall",
)
_CHANNEL_EVENTS = ("channel.opened", "channel.closed", "channel.refunded")
_TEST_EVENT = "webhook.test"
_EVENT_CHECK = "ck_webhook_events_event_type_known"

channel_status = postgresql.ENUM("open", "closed", "refunded", name="channel_status", create_type=False)


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _event_check(values: Sequence[str]) -> None:
    op.drop_constraint(op.f(_EVENT_CHECK), "webhook_events", type_="check")
    op.create_check_constraint(op.f(_EVENT_CHECK), "webhook_events", f"event_type IN ({_sql(values)})")


def upgrade() -> None:
    channel_status.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "channels",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("covenant_id", sa.CHAR(64), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("merchant_id", sa.UUID(), nullable=False),
        sa.Column("buyer_pubkey", sa.CHAR(64), nullable=False),
        sa.Column("capacity_sompi", sa.BigInteger(), nullable=False),
        sa.Column("funding_tx_id", sa.CHAR(64), nullable=False),
        sa.Column("output_index", sa.Integer(), nullable=False),
        sa.Column("open_daa", sa.BigInteger(), nullable=False),
        sa.Column("timeout_daa", sa.BigInteger(), nullable=False),
        sa.Column("last_sequence", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("last_settled_sompi", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("last_voucher_sig", sa.CHAR(128), nullable=True),
        sa.Column("status", channel_status, server_default="open", nullable=False),
        sa.Column("close_tx_id", sa.CHAR(64), nullable=True),
        sa.Column("script_public_key", sa.Text(), nullable=False),
        sa.Column("merchant_pubkey", sa.CHAR(64), nullable=False),
        sa.Column("price_sompi", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "last_settled_sompi <= capacity_sompi", name=op.f("ck_channels_settled_within_capacity")
        ),
        sa.CheckConstraint("last_sequence >= 0", name=op.f("ck_channels_sequence_not_negative")),
        sa.ForeignKeyConstraint(
            ["merchant_id"], ["merchants.id"], name=op.f("fk_channels_merchant_id_merchants"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channels")),
    )
    op.create_index("ix_channels_covenant_id", "channels", ["covenant_id"], unique=True)
    op.create_index("ix_channels_slug", "channels", ["slug"], unique=False)
    op.create_index(
        "uq_channels_funding_tx_id_output_index", "channels", ["funding_tx_id", "output_index"], unique=True
    )
    op.create_index("ix_channels_close_tx_id", "channels", ["close_tx_id"], unique=False)
    op.create_index("ix_channels_merchant_id", "channels", ["merchant_id"], unique=False)
    op.add_column(
        "endpoints",
        sa.Column("channels_enabled", sa.Boolean(), server_default="false", nullable=False),
    )
    _event_check((*_OLD_EVENTS, *_CHANNEL_EVENTS, _TEST_EVENT))


def downgrade() -> None:
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM channels) "
        f"OR EXISTS (SELECT 1 FROM webhook_events WHERE event_type IN ({_sql(_CHANNEL_EVENTS)})) "
        "OR EXISTS (SELECT 1 FROM webhooks WHERE event_types && "
        f"ARRAY[{_sql(_CHANNEL_EVENTS)}]::varchar[]) THEN "
        "RAISE EXCEPTION 'channels or channel webhooks exist; export them before downgrading below 0014_channels'; "
        "END IF; END $$"
    )
    _event_check((*_OLD_EVENTS, _TEST_EVENT))
    op.drop_column("endpoints", "channels_enabled")
    op.drop_index("ix_channels_merchant_id", table_name="channels")
    op.drop_index("ix_channels_close_tx_id", table_name="channels")
    op.drop_index("uq_channels_funding_tx_id_output_index", table_name="channels")
    op.drop_index("ix_channels_slug", table_name="channels")
    op.drop_index("ix_channels_covenant_id", table_name="channels")
    op.drop_table("channels")
    channel_status.drop(op.get_bind(), checkfirst=True)
