"""Wave 4B: stablecoin_settlements, the non-custodial KAS -> USDC/USDT settlement of a KasGate Pay order.

One row per pay order (unique pay_order_id). The buyer's single Kaspa L1 transaction pays the swap input to the
provider's deposit address and the protocol fee to the treasury; the provider pays the merchant the exact invoice
amount. 3-hash reconciliation columns: buyer_kas_txid (unique once set), swap_order_id (unique per provider) /
swap_tx_hash, merchant_stablecoin_tx_hash. The downgrade is guarded: it refuses while settlements exist.

Revision ID: 0023_stablecoin_settlements
Revises: 0022_chain_meta
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023_stablecoin_settlements"
down_revision: str | None = "0022_chain_meta"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUSES = "'created', 'waiting', 'confirming', 'exchanging', 'sending', 'finished', 'failed', 'refunded', 'expired'"


def upgrade() -> None:
    op.create_table(
        "stablecoin_settlements",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("pay_order_id", sa.UUID(), nullable=False),
        sa.Column("merchant_id", sa.UUID(), nullable=False),
        sa.Column("network", sa.String(length=32), nullable=False),
        sa.Column("rail", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="created", nullable=False),
        sa.Column("provider_status", sa.String(length=32), nullable=True),
        sa.Column("merchant_payout_usd", sa.Numeric(18, 6), nullable=False),
        sa.Column("merchant_payout_address", sa.String(length=128), nullable=False),
        sa.Column("buyer_refund_address", sa.String(length=128), nullable=False),
        sa.Column("swap_deposit_address", sa.String(length=128), nullable=False),
        sa.Column("treasury_address", sa.String(length=128), nullable=False),
        sa.Column("swap_input_sompi", sa.BigInteger(), nullable=False),
        sa.Column("protocol_fee_sompi", sa.BigInteger(), nullable=False),
        sa.Column("total_buyer_sompi", sa.BigInteger(), nullable=False),
        sa.Column("oracle_kas_usd", sa.Numeric(18, 8), nullable=False),
        sa.Column("oracle_sources_used", sa.Integer(), nullable=False),
        sa.Column("oracle_dispersion_bps", sa.Integer(), nullable=False),
        sa.Column("spread_bps", sa.Integer(), nullable=False),
        sa.Column("rate_id", sa.String(length=128), nullable=False),
        sa.Column("quote_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("buyer_kas_txid", sa.String(length=64), nullable=True),
        sa.Column("swap_order_id", sa.String(length=128), nullable=False),
        sa.Column("swap_tx_hash", sa.String(length=128), nullable=True),
        sa.Column("merchant_stablecoin_tx_hash", sa.String(length=128), nullable=True),
        sa.Column("receipt_proof", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("rail IN ('base:usdc', 'tron:usdt')", name=op.f("ck_stablecoin_settlements_rail_known")),
        sa.CheckConstraint(
            "provider IN ('mock', 'changenow', 'changelly')", name=op.f("ck_stablecoin_settlements_provider_known")
        ),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name=op.f("ck_stablecoin_settlements_status_known")),
        sa.CheckConstraint("merchant_payout_usd > 0", name=op.f("ck_stablecoin_settlements_payout_positive")),
        sa.CheckConstraint(
            "swap_input_sompi > 0 AND protocol_fee_sompi > 0", name=op.f("ck_stablecoin_settlements_outputs_positive")
        ),
        sa.CheckConstraint(
            "total_buyer_sompi = swap_input_sompi + protocol_fee_sompi",
            name=op.f("ck_stablecoin_settlements_total_is_sum"),
        ),
        sa.CheckConstraint("oracle_kas_usd > 0", name=op.f("ck_stablecoin_settlements_oracle_positive")),
        sa.CheckConstraint(
            "spread_bps >= 0 AND oracle_dispersion_bps >= 0", name=op.f("ck_stablecoin_settlements_bps_not_negative")
        ),
        sa.CheckConstraint(
            "buyer_refund_address <> treasury_address", name=op.f("ck_stablecoin_settlements_refund_not_treasury")
        ),
        sa.CheckConstraint(
            "buyer_refund_address <> swap_deposit_address", name=op.f("ck_stablecoin_settlements_refund_not_deposit")
        ),
        sa.CheckConstraint(
            "(status = 'finished') = (settled_at IS NOT NULL)",
            name=op.f("ck_stablecoin_settlements_finished_has_settled_at"),
        ),
        sa.CheckConstraint(
            "settled_at IS NULL OR (buyer_kas_txid IS NOT NULL AND merchant_stablecoin_tx_hash IS NOT NULL)",
            name=op.f("ck_stablecoin_settlements_settled_has_three_hashes"),
        ),
        sa.ForeignKeyConstraint(
            ["pay_order_id"],
            ["pay_orders.id"],
            name=op.f("fk_stablecoin_settlements_pay_order_id_pay_orders"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["merchants.id"],
            name=op.f("fk_stablecoin_settlements_merchant_id_merchants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stablecoin_settlements")),
    )
    op.create_index(
        "ix_stablecoin_settlements_pay_order_id", "stablecoin_settlements", ["pay_order_id"], unique=True
    )
    op.create_index("ix_stablecoin_settlements_merchant_id", "stablecoin_settlements", ["merchant_id"])
    op.create_index("ix_stablecoin_settlements_created_at", "stablecoin_settlements", ["created_at"])
    op.create_index("ix_stablecoin_settlements_status", "stablecoin_settlements", ["status"])
    op.create_index(
        "ix_stablecoin_settlements_buyer_kas_txid",
        "stablecoin_settlements",
        ["buyer_kas_txid"],
        unique=True,
        postgresql_where=sa.text("buyer_kas_txid IS NOT NULL"),
    )
    op.create_index(
        "ix_stablecoin_settlements_provider_swap_order_id",
        "stablecoin_settlements",
        ["provider", "swap_order_id"],
        unique=True,
    )
    # One merchant payout transaction can settle one order only (stored lower-case by the gateway).
    op.create_index(
        "uq_stablecoin_settlements_rail_payout_hash",
        "stablecoin_settlements",
        ["rail", "merchant_stablecoin_tx_hash"],
        unique=True,
        postgresql_where=sa.text("merchant_stablecoin_tx_hash IS NOT NULL"),
    )


def downgrade() -> None:
    # Guarded like 0021: never silently drop a merchant's settlement books.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM stablecoin_settlements) THEN "
        "RAISE EXCEPTION 'stablecoin settlements exist; export them before downgrading below "
        "0023_stablecoin_settlements'; END IF; END $$"
    )
    op.drop_table("stablecoin_settlements")
