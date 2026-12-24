"""Opt-in "Merchants Accepting KasGate" showcase profiles (merchant_showcase_profiles).

Revision ID: 0036_merchant_showcase
Revises: 0035_directory_category_cleanup
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036_merchant_showcase"
down_revision: str | Sequence[str] | None = "0035_directory_category_cleanup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "merchant_showcase_profiles"
CHANNEL_TYPES = ("online_store", "shopify", "woocommerce", "brick_and_mortar", "website")
CATEGORIES = ("retail", "food-and-drink", "digital-goods", "services", "hospitality", "gaming", "other")
STATUSES = ("draft", "pending", "approved", "rejected")


def _sql(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("opted_in", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="draft", nullable=False),
        sa.Column("business_name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("website_url", sa.String(length=500), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("short_description", sa.String(length=240), nullable=False),
        sa.Column("city", sa.String(length=80), nullable=True),
        sa.Column("country", sa.String(length=80), nullable=True),
        sa.Column("logo_url", sa.String(length=500), nullable=True),
        sa.Column("pay_link_slug", sa.String(length=100), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by_merchant_id", sa.Uuid(), nullable=True),
        sa.Column("rejection_reason", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_merchant_showcase_profiles")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["merchants.id"],
            name=op.f("fk_merchant_showcase_profiles_merchant_id_merchants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by_merchant_id"],
            ["merchants.id"],
            name=op.f("fk_merchant_showcase_profiles_reviewed_by_merchant_id_merchants"),
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("merchant_id", name=op.f("uq_merchant_showcase_profiles_merchant_id")),
        sa.UniqueConstraint("slug", name=op.f("uq_merchant_showcase_profiles_slug")),
        sa.CheckConstraint(f"status IN ({_sql(STATUSES)})", name=op.f("ck_merchant_showcase_profiles_status_known")),
        sa.CheckConstraint(
            f"channel_type IN ({_sql(CHANNEL_TYPES)})",
            name=op.f("ck_merchant_showcase_profiles_channel_type_known"),
        ),
        sa.CheckConstraint(
            f"category IN ({_sql(CATEGORIES)})", name=op.f("ck_merchant_showcase_profiles_category_known")
        ),
        sa.CheckConstraint(
            "website_url LIKE 'https://%'", name=op.f("ck_merchant_showcase_profiles_website_url_https")
        ),
        sa.CheckConstraint(
            "logo_url IS NULL OR logo_url LIKE 'https://%'", name=op.f("ck_merchant_showcase_profiles_logo_url_https")
        ),
    )
    op.create_index(
        "ix_merchant_showcase_profiles_public",
        TABLE,
        ["opted_in", "status", "category", "channel_type"],
    )


def downgrade() -> None:
    op.drop_index("ix_merchant_showcase_profiles_public", table_name=TABLE)
    op.drop_table(TABLE)
