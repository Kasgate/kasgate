"""Merchant filing currency and local-currency checkout prices.

Revision ID: 0043_merchant_local_currency
Revises: 0042_refund_kas_usd_rate
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0043_merchant_local_currency"
down_revision: str | None = "0042_refund_kas_usd_rate"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CURRENCIES = "'USD', 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK'"


def upgrade() -> None:
    op.add_column(
        "merchants",
        sa.Column("filing_currency", sa.String(3), nullable=False, server_default="USD"),
    )
    op.create_check_constraint("filing_currency_known", "merchants", f"filing_currency IN ({_CURRENCIES})")
    # Nullable: orders and refunds recorded before this release stay blank (no backfill).
    op.add_column("pay_orders", sa.Column("price_currency", sa.String(3), nullable=True))
    op.add_column("pay_orders", sa.Column("fiat_amount", sa.Numeric(18, 2), nullable=True))
    op.add_column("pay_orders", sa.Column("usd_fiat_rate", sa.Numeric(20, 8), nullable=True))
    op.add_column("pay_orders", sa.Column("filing_currency", sa.String(3), nullable=True))
    op.add_column("pay_orders", sa.Column("kas_filing_rate_at_sale", sa.Numeric(20, 8), nullable=True))
    op.add_column("pay_refunds", sa.Column("kas_filing_rate_at_refund", sa.Numeric(20, 8), nullable=True))


def downgrade() -> None:
    op.drop_column("pay_refunds", "kas_filing_rate_at_refund")
    op.drop_column("pay_orders", "kas_filing_rate_at_sale")
    op.drop_column("pay_orders", "filing_currency")
    op.drop_column("pay_orders", "usd_fiat_rate")
    op.drop_column("pay_orders", "fiat_amount")
    op.drop_column("pay_orders", "price_currency")
    op.drop_constraint("filing_currency_known", "merchants", type_="check")
    op.drop_column("merchants", "filing_currency")
