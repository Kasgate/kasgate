"""Normalize built-in directory endpoint categories into five kebab-case buckets.

Revision ID: 0035_directory_category_cleanup
Revises: 0034_pricing_abuse_resistance
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035_directory_category_cleanup"
down_revision: str | Sequence[str] | None = "0034_pricing_abuse_resistance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CATEGORY_UPDATES: tuple[tuple[str, str], ...] = (
    ("gatekeeper", "kaspa"),
    ("kaspa-network", "kaspa"),
    ("kaspa-address", "kaspa"),
    ("kaspa-tx", "kaspa"),
    ("kas-price", "market-data"),
    ("crypto-prices", "market-data"),
    ("url-to-markdown", "web-tools"),
    ("url-screenshot", "web-tools"),
    ("pdf-to-markdown", "web-tools"),
    ("rss-to-json", "web-tools"),
    ("web-metadata", "web-tools"),
    ("dns-whois", "network-security"),
    ("domain-security", "network-security"),
    ("weather", "utilities"),
)


def upgrade() -> None:
    conn = op.get_bind()
    stmt = sa.text(
        "UPDATE endpoints SET category = :category WHERE slug = :slug AND (category IS DISTINCT FROM :category)"
    )
    for slug, category in CATEGORY_UPDATES:
        conn.execute(stmt, {"slug": slug, "category": category})


def downgrade() -> None:
    # Data-only normalization cannot reconstruct prior ad-hoc categories safely.
    pass
