"""Allow Romanian lei (RON) as a merchant filing currency.

Revision ID: 0045_ron_filing_currency
Revises: 0044_pay_any_invoice
Create Date: 2027-01-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0045_ron_filing_currency"
down_revision: str | None = "0044_pay_any_invoice"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD = "'USD', 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK'"


def _replace(currencies: str) -> None:
    op.drop_constraint("filing_currency_known", "merchants", type_="check")
    op.create_check_constraint("filing_currency_known", "merchants", f"filing_currency IN ({currencies})")


def upgrade() -> None:
    _replace(_OLD + ", 'RON'")


def downgrade() -> None:
    op.execute("UPDATE merchants SET filing_currency = 'USD' WHERE filing_currency = 'RON'")
    _replace(_OLD)
