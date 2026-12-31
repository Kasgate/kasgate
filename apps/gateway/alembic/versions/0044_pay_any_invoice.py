"""Add pay any invoice gateway tables and outreach lead tables.

Revision ID: 0044_pay_any_invoice
Revises: 0043_merchant_local_currency
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0044_pay_any_invoice"
down_revision: str | None = "0043_merchant_local_currency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCES = "'web', 'mcp', 'x402'"
_RAILS = "'base:usdc', 'base:usdt', 'bnb:usdt', 'solana:usdt'"
_CHAINS = "'base', 'bnb', 'solana'"
_ASSETS = "'USDC', 'USDT'"
_PROVIDERS = "'mock', 'live'"
_STATUSES = (
    "'creating', 'awaiting_payment', 'confirming', 'exchanging', 'sending', "
    "'delivered', 'refund_pending', 'refunded', 'needs_review', 'expired', 'cancelled'"
)


def upgrade() -> None:
    op.create_table(
        "external_invoice_quotes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("network", sa.String(32), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("rail", sa.String(16), nullable=False),
        sa.Column("chain", sa.String(16), nullable=False),
        sa.Column("asset", sa.String(16), nullable=False),
        sa.Column("recipient_address", sa.String(128), nullable=False),
        sa.Column("amount_decimal", sa.String(64), nullable=False),
        sa.Column("amount_atomic", sa.Numeric(38, 0), nullable=False),
        sa.Column("amount_usd", sa.Numeric(18, 6), nullable=False),
        sa.Column("refund_address", sa.String(128), nullable=False),
        sa.Column("invoice_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invoice_reference_encrypted", sa.LargeBinary(), nullable=True),
        sa.Column("invoice_fingerprint", sa.String(64), nullable=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_rate_id", sa.String(1024), nullable=False),
        sa.Column("deposit_amount_sompi", sa.BigInteger(), nullable=False),
        sa.Column("platform_fee_sompi", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("total_buyer_sompi", sa.BigInteger(), nullable=False),
        sa.Column("oracle_kas_usd", sa.Numeric(18, 8), nullable=False),
        sa.Column("oracle_sources_used", sa.Integer(), nullable=False),
        sa.Column("oracle_dispersion_bps", sa.Integer(), nullable=False),
        sa.Column("spread_bps", sa.Integer(), nullable=False),
        sa.Column("quote_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("send_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("test_scenario", sa.String(32), nullable=True),
        sa.Column("consumed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(f"source IN ({_SOURCES})", name="ck_external_invoice_quotes_source_known"),
        sa.CheckConstraint(f"rail IN ({_RAILS})", name="ck_external_invoice_quotes_rail_known"),
        sa.CheckConstraint(f"chain IN ({_CHAINS})", name="ck_external_invoice_quotes_chain_known"),
        sa.CheckConstraint(f"asset IN ({_ASSETS})", name="ck_external_invoice_quotes_asset_known"),
        sa.CheckConstraint(f"provider IN ({_PROVIDERS})", name="ck_external_invoice_quotes_provider_known"),
        sa.CheckConstraint("amount_atomic > 0 AND amount_usd > 0", name="ck_external_invoice_quotes_amount_positive"),
        sa.CheckConstraint(
            "deposit_amount_sompi > 0 AND platform_fee_sompi = 0",
            name="ck_external_invoice_quotes_zero_platform_fee",
        ),
        sa.CheckConstraint(
            "total_buyer_sompi = deposit_amount_sompi",
            name="ck_external_invoice_quotes_total_equals_deposit",
        ),
        sa.CheckConstraint(
            "oracle_kas_usd > 0 AND spread_bps >= 0",
            name="ck_external_invoice_quotes_oracle_and_spread_valid",
        ),
    )
    op.create_index("ix_external_invoice_quotes_created_at", "external_invoice_quotes", ["created_at"])
    op.create_index("ix_external_invoice_quotes_expires_at", "external_invoice_quotes", ["quote_expires_at"])

    op.create_table(
        "external_invoice_payments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "quote_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("external_invoice_quotes.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("network", sa.String(32), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("rail", sa.String(16), nullable=False),
        sa.Column("chain", sa.String(16), nullable=False),
        sa.Column("asset", sa.String(16), nullable=False),
        sa.Column("recipient_address", sa.String(128), nullable=False),
        sa.Column("amount_decimal", sa.String(64), nullable=False),
        sa.Column("amount_atomic", sa.Numeric(38, 0), nullable=False),
        sa.Column("amount_usd", sa.Numeric(18, 6), nullable=False),
        sa.Column("refund_address", sa.String(128), nullable=False),
        sa.Column("invoice_reference_encrypted", sa.LargeBinary(), nullable=True),
        sa.Column("invoice_fingerprint", sa.String(64), nullable=True),
        sa.Column("store_domain", sa.String(253), nullable=True),
        sa.Column("outreach_opt_in", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("outreach_recorded", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_order_id", sa.String(128), nullable=True),
        sa.Column("deposit_address", sa.String(128), nullable=True),
        sa.Column("deposit_amount_sompi", sa.BigInteger(), nullable=False),
        sa.Column("platform_fee_sompi", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("total_buyer_sompi", sa.BigInteger(), nullable=False),
        sa.Column("oracle_kas_usd", sa.Numeric(18, 8), nullable=False),
        sa.Column("spread_bps", sa.Integer(), nullable=False),
        sa.Column("quote_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("send_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invoice_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("unpaid_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="creating"),
        sa.Column("partner_status", sa.String(32), nullable=True),
        sa.Column("late_delivery", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("excess_payout", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("buyer_kas_txid", sa.String(64), nullable=True),
        sa.Column("detected_sender_address", sa.String(128), nullable=True),
        sa.Column("payout_tx_hash", sa.String(128), nullable=True),
        sa.Column("payout_output_index", sa.Integer(), nullable=True),
        sa.Column("actual_output_atomic", sa.Numeric(38, 0), nullable=True),
        sa.Column("refund_txid", sa.String(64), nullable=True),
        sa.Column("refund_amount_sompi", sa.BigInteger(), nullable=True),
        sa.Column("secret_hash", sa.String(64), nullable=False),
        sa.Column("idempotency_key_hash", sa.String(64), nullable=False),
        sa.Column("request_body_hash", sa.String(64), nullable=False),
        sa.Column("client_ip_hash", sa.String(64), nullable=True),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("test_scenario", sa.String(32), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(300), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("monitor_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(f"source IN ({_SOURCES})", name="ck_external_invoice_payments_source_known"),
        sa.CheckConstraint(f"rail IN ({_RAILS})", name="ck_external_invoice_payments_rail_known"),
        sa.CheckConstraint(f"chain IN ({_CHAINS})", name="ck_external_invoice_payments_chain_known"),
        sa.CheckConstraint(f"asset IN ({_ASSETS})", name="ck_external_invoice_payments_asset_known"),
        sa.CheckConstraint(f"provider IN ({_PROVIDERS})", name="ck_external_invoice_payments_provider_known"),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name="ck_external_invoice_payments_status_known"),
        sa.CheckConstraint("amount_atomic > 0 AND amount_usd > 0", name="ck_external_invoice_payments_amount_positive"),
        sa.CheckConstraint(
            "deposit_amount_sompi > 0 AND platform_fee_sompi = 0",
            name="ck_external_invoice_payments_zero_platform_fee",
        ),
        sa.CheckConstraint(
            "total_buyer_sompi = deposit_amount_sompi",
            name="ck_external_invoice_payments_total_equals_deposit",
        ),
        sa.CheckConstraint(
            "refund_amount_sompi IS NULL OR refund_amount_sompi > 0",
            name="ck_external_invoice_payments_refund_positive",
        ),
    )
    op.create_index("ix_external_invoice_payments_quote_id", "external_invoice_payments", ["quote_id"], unique=True)
    op.create_index(
        "ix_external_invoice_payments_idempotency_key_hash",
        "external_invoice_payments",
        ["idempotency_key_hash"],
        unique=True,
    )
    op.create_index("ix_external_invoice_payments_created_at", "external_invoice_payments", ["created_at"])
    op.create_index("ix_external_invoice_payments_status", "external_invoice_payments", ["status"])
    op.create_index("ix_external_invoice_payments_recipient", "external_invoice_payments", ["recipient_address"])
    op.create_index(
        "ix_external_invoice_payments_client_ip_status",
        "external_invoice_payments",
        ["client_ip_hash", "status"],
    )
    op.create_index(
        "uq_external_invoice_payments_network_kas_txid",
        "external_invoice_payments",
        ["network", "buyer_kas_txid"],
        unique=True,
        postgresql_where=sa.text("buyer_kas_txid IS NOT NULL"),
    )
    op.create_index(
        "uq_external_invoice_payments_provider_order",
        "external_invoice_payments",
        ["provider", "provider_order_id"],
        unique=True,
        postgresql_where=sa.text("provider_order_id IS NOT NULL"),
    )
    op.create_index(
        "uq_external_invoice_payments_destination_payout",
        "external_invoice_payments",
        ["chain", "payout_tx_hash", "payout_output_index"],
        unique=True,
        postgresql_where=sa.text("payout_tx_hash IS NOT NULL"),
    )
    op.create_index(
        "uq_external_invoice_payments_active_invoice",
        "external_invoice_payments",
        ["network", "invoice_fingerprint"],
        unique=True,
        postgresql_where=sa.text(
            "invoice_fingerprint IS NOT NULL AND status NOT IN ('expired', 'cancelled', 'refunded')"
        ),
    )

    op.create_table(
        "external_invoice_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "payment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("external_invoice_payments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("from_status", sa.String(24), nullable=True),
        sa.Column("to_status", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_external_invoice_events_payment_id", "external_invoice_events", ["payment_id"])
    op.create_index("ix_external_invoice_events_created_at", "external_invoice_events", ["created_at"])

    op.create_table(
        "merchant_outreach_leads",
        sa.Column("domain", sa.String(253), primary_key=True, nullable=False),
        sa.Column("first_seen_week", sa.Date(), nullable=False),
        sa.Column("last_seen_week", sa.Date(), nullable=False),
        sa.Column("seen_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("seen_count >= 1", name="ck_merchant_outreach_leads_seen_count_positive"),
    )
    op.create_index("ix_merchant_outreach_leads_last_seen_week", "merchant_outreach_leads", ["last_seen_week"])

    op.create_table(
        "outreach_suppressions",
        sa.Column("domain_sha256", sa.String(64), primary_key=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("outreach_suppressions")
    op.drop_table("merchant_outreach_leads")
    op.drop_table("external_invoice_events")
    op.drop_table("external_invoice_payments")
    op.drop_table("external_invoice_quotes")
