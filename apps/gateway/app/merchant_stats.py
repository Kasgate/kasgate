"""Shared filter for merchant counts and sales or volume stats."""

from sqlalchemy.sql.elements import ColumnElement

from app.models import Merchant


def public_merchants() -> ColumnElement[bool]:
    """Merchants counted in public, admin and metrics totals. Internal or test merchants are left out."""
    return Merchant.is_internal.is_(False)
