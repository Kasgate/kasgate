"""Shared volume caps for stablecoin swaps (server-side, DB-backed, atomic).

* Single payment: `SWAP_BETA_MAX_CHECKOUT_USD` (default $250).
* Per merchant or recipient per UTC day: `SWAP_BETA_DAILY_MERCHANT_CAP_USD` (default $2,500).
* Combined global per UTC day: `SWAP_BETA_DAILY_GLOBAL_CAP_USD` (default $10,000), shared across
  merchant stablecoin settlements and external invoice payments under one advisory lock.

A record counts against the daily caps when it was created this UTC day and is finished/delivered, or still active:
not failed / refunded / expired / cancelled, and either already paid by the buyer (`buyer_kas_txid` set) or with an
unexpired quote. Both `enforce_beta_caps` and `enforce_invoice_swap_caps` take the same transaction-scoped
PostgreSQL advisory lock first, so concurrent swaps serialise and can never together exceed a cap; the caller inserts
its own row in the SAME transaction before committing.
"""

import uuid
from datetime import datetime, time
from decimal import Decimal
from typing import Final

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.config import Settings
from app.models import ExternalInvoicePayment, StablecoinSettlement
from app.swap.types import RELEASED_STATUSES, SwapCapExceededError, SwapOrderStatus

# pg_advisory_xact_lock key of the stablecoin cap check (ASCII "kgswapca" as a positive signed 64-bit integer).
SWAP_CAP_LOCK_KEY: Final = 0x6B67737761706361
INVOICE_RELEASED_STATUSES: Final[tuple[str, ...]] = ("expired", "cancelled", "refunded")


def utc_day_start(now: datetime) -> datetime:
    return datetime.combine(now.date(), time(0), tzinfo=now.tzinfo)


def counted_clause(now: datetime) -> ColumnElement[bool]:
    model = StablecoinSettlement
    released = [status.value for status in RELEASED_STATUSES]
    return and_(
        model.created_at >= utc_day_start(now),
        or_(
            model.status == SwapOrderStatus.FINISHED.value,
            and_(
                model.status.not_in(released),
                or_(model.buyer_kas_txid.is_not(None), model.quote_expires_at > now),
            ),
        ),
    )


def invoice_counted_clause(now: datetime) -> ColumnElement[bool]:
    model = ExternalInvoicePayment
    return and_(
        model.created_at >= utc_day_start(now),
        or_(
            model.status == "delivered",
            and_(
                model.status.not_in(INVOICE_RELEASED_STATUSES),
                or_(model.buyer_kas_txid.is_not(None), model.quote_expires_at > now),
            ),
        ),
    )


async def invoice_daily_volume(
    db: AsyncSession, now: datetime, recipient_address: str | None = None
) -> Decimal:
    query = select(func.coalesce(func.sum(ExternalInvoicePayment.amount_usd), 0)).where(invoice_counted_clause(now))
    if recipient_address is not None:
        query = query.where(func.lower(ExternalInvoicePayment.recipient_address) == recipient_address.lower())
    return Decimal((await db.execute(query)).scalar_one())


async def daily_volume(db: AsyncSession, now: datetime, merchant_id: uuid.UUID | None = None) -> Decimal:
    query = select(func.coalesce(func.sum(StablecoinSettlement.merchant_payout_usd), 0)).where(counted_clause(now))
    if merchant_id is not None:
        query = query.where(StablecoinSettlement.merchant_id == merchant_id)
        return Decimal((await db.execute(query)).scalar_one())
    settlement_total = Decimal((await db.execute(query)).scalar_one())
    invoice_total = await invoice_daily_volume(db, now)
    return settlement_total + invoice_total


def check_single_checkout(settings: Settings, amount_usd: Decimal) -> None:
    if amount_usd > settings.swap_beta_max_checkout_usd:
        raise SwapCapExceededError(
            f"${amount_usd} exceeds the single-payment cap of ${settings.swap_beta_max_checkout_usd}"
        )


async def enforce_beta_caps(
    db: AsyncSession, settings: Settings, *, merchant_id: uuid.UUID, amount_usd: Decimal, now: datetime
) -> None:
    """Raise SwapCapExceededError when `amount_usd` would break a cap. Holds the cap lock until the caller's commit."""
    check_single_checkout(settings, amount_usd)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SWAP_CAP_LOCK_KEY})
    merchant_total = await daily_volume(db, now, merchant_id)
    if merchant_total + amount_usd > settings.swap_beta_daily_merchant_cap_usd:
        raise SwapCapExceededError(
            "the merchant's daily stablecoin cap of "
            f"${settings.swap_beta_daily_merchant_cap_usd} would be exceeded"
        )
    global_total = await daily_volume(db, now)
    if global_total + amount_usd > settings.swap_beta_daily_global_cap_usd:
        raise SwapCapExceededError(
            f"the global daily stablecoin cap of ${settings.swap_beta_daily_global_cap_usd} would be exceeded"
        )


async def enforce_invoice_swap_caps(
    db: AsyncSession, settings: Settings, *, recipient_address: str, amount_usd: Decimal, now: datetime
) -> None:
    """Enforce single, per-recipient, and combined global daily caps under the shared advisory lock."""
    check_single_checkout(settings, amount_usd)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SWAP_CAP_LOCK_KEY})
    recipient_total = await invoice_daily_volume(db, now, recipient_address=recipient_address)
    if recipient_total + amount_usd > settings.swap_beta_daily_merchant_cap_usd:
        raise SwapCapExceededError("The daily limit for this recipient would be exceeded.")
    global_total = await daily_volume(db, now)
    if global_total + amount_usd > settings.swap_beta_daily_global_cap_usd:
        raise SwapCapExceededError("The daily swap limit would be exceeded.")
