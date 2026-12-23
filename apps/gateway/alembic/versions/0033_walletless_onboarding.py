"""Walletless merchant onboarding: nullable kaspa_address, email_verified_at, payout profiles, and passkeys.

Revision ID: 0033_walletless_onboarding
Revises: 0032_merchant_offramp_hooks
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0033_walletless_onboarding"
down_revision: str | Sequence[str] | None = "0032_merchant_offramp_hooks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "merchants",
        "kaspa_address",
        existing_type=sa.String(length=100),
        nullable=True,
    )
    op.add_column(
        "merchants",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "merchant_payout_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "merchant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "merchants.id",
                name="fk_merchant_payout_profiles_merchant_id_merchants",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("payout_mode", sa.String(length=16), nullable=False, server_default=sa.text("'kas'")),
        sa.Column("settlement_asset", sa.String(length=32), nullable=True),
        sa.Column("settlement_address", sa.String(length=128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name="pk_merchant_payout_profiles"),
        sa.UniqueConstraint("merchant_id", name="uq_merchant_payout_profiles_merchant_id"),
        sa.CheckConstraint(
            "payout_mode IN ('kas', 'stablecoin')",
            name="ck_merchant_payout_profiles_payout_mode_valid",
        ),
        sa.CheckConstraint(
            "settlement_asset IS NULL OR settlement_asset IN ('usdc:base', 'usdt:base', 'usdt:bnb', 'usdt:solana')",
            name="ck_merchant_payout_profiles_settlement_asset_valid",
        ),
        sa.CheckConstraint(
            "(settlement_asset IS NULL) = (settlement_address IS NULL)",
            name="ck_merchant_payout_profiles_settlement_pair",
        ),
    )

    op.create_table(
        "merchant_passkeys",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "merchant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "merchants.id",
                name="fk_merchant_passkeys_merchant_id_merchants",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("credential_id", sa.String(length=512), nullable=False),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("label", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_merchant_passkeys"),
        sa.CheckConstraint("sign_count >= 0", name="ck_merchant_passkeys_sign_count_non_negative"),
    )
    op.create_index("ix_merchant_passkeys_merchant_id", "merchant_passkeys", ["merchant_id"], unique=False)
    op.create_index("ix_merchant_passkeys_credential_id", "merchant_passkeys", ["credential_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_merchant_passkeys_credential_id", table_name="merchant_passkeys")
    op.drop_index("ix_merchant_passkeys_merchant_id", table_name="merchant_passkeys")
    op.drop_table("merchant_passkeys")
    op.drop_table("merchant_payout_profiles")
    op.drop_column("merchants", "email_verified_at")
    op.alter_column(
        "merchants",
        "kaspa_address",
        existing_type=sa.String(length=100),
        nullable=False,
    )
