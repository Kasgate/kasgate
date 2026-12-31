"""KasGate Pay merchant ops core (Wave 3 Track A, kaspa:mainnet and testnet-10, strictly non-custodial).

Pure helpers shared by the checkout (app.pay_checkout) and the merchant ops API (app.pay_ops):

* Order matching inputs: `order_id`, `invoice_id`, `line_items` and `customer_refund_address` on a session.
* Locked-in pricing: the KAS/USD rate is locked for RATE_LOCK_SECONDS (900 s, the session lifetime).
* Platform fee on Pay orders: `max(ceil(gross_sompi * PLATFORM_FEE_BPS / 10_000), 0.2 KAS)` (default 0.75 %), capped at
  the gross, and exactly 0 when PLATFORM_FEE_BPS=0 (the testnet-10 launch tier). Accounting only: the gateway never
  takes custody. Direct L1 applies at >= 26.67 KAS; below it a Pay payment routes through vault / voucher (app.fees).
* Itemized receipts: `kasgate-pay-itemized-receipt-v1`, BIP-340 signed (sandbox key for demo sessions).
* Durable storage: sessions of AUTHENTICATED merchants are upserted into `pay_orders` on create (best effort, never
  breaking the Redis checkout path); SETTLED sessions of any REGISTERED merchant (auto.js checkouts carry no
  API key) are persisted too, with `merchant_authenticated` recording which. The settle-time write is strict (it
  raises) and runs BEFORE Redis says "settled", so a settled order and its pay.* webhooks are never silently dropped.
  The webhook events are queued in the same transaction.

Unauthenticated PENDING sessions are never persisted (anyone can name any merchant_id there, so they must not fill the
table), and a merchant_id that is not a registered merchant UUID is never persisted at all.
"""

import asyncio
import hashlib
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.bip340 import public_key_from_secret, sign_schnorr, tagged_hash
from app.config import get_settings
from app.fees import PAY_FEE_BPS_DEFAULT, pay_fee_sompi, pay_settlement_route
from app.models import Merchant, PayLink, PayOrder, StablecoinSettlement
from app.webhooks import enqueue_event, stablecoin_settlement_block
from app.x402_v2 import canonical_json

if TYPE_CHECKING:
    from app.pay_checkout import PaySession

logger = logging.getLogger("kasgate.pay.orders")

SOMPI_PER_KAS: Final = 100_000_000
RATE_LOCK_SECONDS: Final = 900
MAX_LINE_ITEMS: Final = 100
MAX_LINE_QUANTITY: Final = 1_000_000
RECEIPT_ID_TAG: Final = "kasgate-pay-receipt-id-v1"
PERSIST_ATTEMPTS: Final = 2
PERSIST_RETRY_DELAY_SECONDS: float = 0.05
ITEMIZED_RECEIPT_SCHEME: Final = "kasgate-pay-itemized-receipt-v1"
ITEMIZED_RECEIPT_TAG: Final = "KasGate-Pay-Itemized-Receipt-v1"
SETTLEMENT_MODE_L1: Final = "l1"
SETTLEMENT_MODE_SANDBOX: Final = "tn10_sandbox"

EVENT_KAS_CONFIRMED: Final = "pay.kas_confirmed"
EVENT_STABLECOIN_SETTLED: Final = "pay.stablecoin_settled"
EVENT_RECONCILED: Final = "pay.reconciled"
EVENT_REFUND_CREATED: Final = "pay.refund_created"
EVENT_REFUND_COMPLETED: Final = "pay.refund_completed"

_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_USD_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,2})?$")
_CENT: Final = Decimal("0.01")


# ---------------------------------------------------------------- order matching inputs


class LineItem(BaseModel):
    """One itemized line: `unit_usd` is a decimal string (cents), `quantity` a positive integer."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    name: str = Field(min_length=1, max_length=200)
    sku: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
    quantity: int = Field(ge=1, le=MAX_LINE_QUANTITY)
    unit_usd: str = Field(min_length=1, max_length=12)

    @field_validator("name")
    @classmethod
    def _printable(cls, value: str) -> str:
        if _CONTROL_RE.search(value) or not value.strip():
            raise ValueError("must be printable text")
        return value

    @field_validator("unit_usd")
    @classmethod
    def _usd(cls, value: str) -> str:
        if not _USD_RE.fullmatch(value):
            raise ValueError("must be a non-negative USD amount with at most 2 decimals, e.g. '4.99'")
        return format(Decimal(value).quantize(_CENT), "f")

    @property
    def total_usd(self) -> Decimal:
        return Decimal(self.unit_usd) * self.quantity


def line_items_total(items: Sequence[LineItem]) -> Decimal:
    return sum((item.total_usd for item in items), Decimal(0)).quantize(_CENT)


# ---------------------------------------------------------------- money


def platform_fee_sompi(gross_sompi: int) -> int:
    """`ceil(gross * PLATFORM_FEE_BPS / 10_000)` (env settings; defaults 75 bps / 0.2 KAS minimum), waived to exactly 0
    (no fee output) when that is below PLATFORM_FEE_MIN_SOMPI, i.e. under 26.67 KAS at 75 bps, and when
    PLATFORM_FEE_BPS=0 (launch tier). KasGate Pay only: the 402 proxy rate is the negotiated fee version (app.fees)."""
    if gross_sompi <= 0:
        raise ValueError("gross_sompi must be positive")
    settings = get_settings()
    fee = pay_fee_sompi(gross_sompi, settings.platform_fee_bps, settings.platform_fee_min_sompi)
    return min(fee, gross_sompi)


def kas_str(sompi: int) -> str:
    return format((Decimal(sompi) / SOMPI_PER_KAS).quantize(Decimal("0.00000001")), "f")


def usd_str(value: Decimal) -> str:
    return format(value.quantize(_CENT, rounding=ROUND_HALF_UP), "f")


def usd_of_sompi(sompi: int, rate: Decimal) -> Decimal:
    return (Decimal(sompi) * rate / SOMPI_PER_KAS).quantize(_CENT, rounding=ROUND_HALF_UP)


def sompi_of_usd(usd: Decimal, rate: Decimal) -> int:
    if rate <= 0:
        raise ValueError("rate must be positive")
    return int((usd * SOMPI_PER_KAS / rate).to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class PayFigures:
    platform_fee_sompi: int
    platform_fee_usd: Decimal
    net_settlement_sompi: int
    net_settlement_usd: Decimal
    platform_fee_bps: int = PAY_FEE_BPS_DEFAULT
    settlement_route: Literal["direct_l1", "vault_voucher"] = "direct_l1"

    def as_session_fields(self) -> dict[str, Any]:
        return {
            "platform_fee_bps": self.platform_fee_bps,
            "settlement_route": self.settlement_route,
            "platform_fee_sompi": self.platform_fee_sompi,
            "platform_fee_kas": kas_str(self.platform_fee_sompi),
            "platform_fee_usd": usd_str(self.platform_fee_usd),
            "net_settlement_sompi": self.net_settlement_sompi,
            "net_settlement_kas": kas_str(self.net_settlement_sompi),
            "net_settlement_usd": usd_str(self.net_settlement_usd),
        }


def pay_figures(gross_sompi: int, amount_usd: Decimal, rate: Decimal) -> PayFigures:
    fee = platform_fee_sompi(gross_sompi)
    fee_usd = min(usd_of_sompi(fee, rate), amount_usd)
    return PayFigures(
        platform_fee_sompi=fee,
        platform_fee_usd=fee_usd,
        net_settlement_sompi=gross_sompi - fee,
        net_settlement_usd=amount_usd - fee_usd,
        platform_fee_bps=get_settings().platform_fee_bps,
        settlement_route=pay_settlement_route(gross_sompi),
    )


def receipt_id_for(session_id: str) -> str:
    """Deterministic, reserved at session creation: `rcpt_` + 32 hex of a domain-separated hash of the session id."""
    return "rcpt_" + hashlib.sha256(f"{RECEIPT_ID_TAG}\n{session_id}".encode()).hexdigest()[:32]


# ---------------------------------------------------------------- itemized receipts


def itemized_receipt_digest(fields: dict[str, Any]) -> bytes:
    return tagged_hash(ITEMIZED_RECEIPT_TAG, canonical_json(fields).encode("utf-8"))


def settlement_receipt_sha256(receipt: dict[str, Any] | None) -> str | None:
    """sha256 of the canonical settlement receipt (kasgate-receipt-v1), so the itemized receipt commits to it."""
    if receipt is None:
        return None
    return hashlib.sha256(canonical_json(receipt).encode("utf-8")).hexdigest()


def itemized_receipt_fields(session: "PaySession", *, issued_at_utc: str, secret: bytes) -> dict[str, Any]:
    """The canonical signed payload. It binds the merchant (id + whether the session was created with their API key),
    the deposit address, the rate lock and the settlement receipt, so an unauthenticated receipt can never pass for an
    authenticated one or for another merchant's."""
    return {
        "scheme": ITEMIZED_RECEIPT_SCHEME,
        "network": session.network,
        "key_id": public_key_from_secret(secret).hex(),
        "receipt_id": session.receipt_id,
        "session_id": session.session_id,
        "order_id": session.order_id,
        "invoice_id": session.invoice_id,
        "issued_at_utc": issued_at_utc,
        "line_items": [item.model_dump(mode="json") for item in session.line_items or []],
        "gross_usd": session.amount_usd,
        "kas_amount": kas_str(session.quoted_sompi),
        "kas_usd_rate": session.kas_usd_rate,
        "rate_locked_at": session.rate_locked_at,
        "rate_expires_at": session.rate_expires_at,
        "rate_lock_seconds": session.rate_lock_seconds or RATE_LOCK_SECONDS,
        "merchant_id": session.merchant_id,
        "merchant_authenticated": session.merchant_authenticated,
        "deposit_address": session.deposit_address,
        "settlement_receipt_sha256": settlement_receipt_sha256(session.receipt),
        "platform_fee_kas": session.platform_fee_kas,
        "net_settlement_kas": session.net_settlement_kas,
        "kas_tx_id": session.kas_tx_id,
        "settlement_tx_hash": session.settlement_tx_hash,
        "settlement_mode": session.settlement_mode,
        "payment_kind": "sandbox" if session.demo else "pay",
    }


def sign_itemized_receipt(secret: bytes, fields: dict[str, Any], aux: bytes) -> dict[str, Any]:
    """CPU-bound pure-Python BIP-340: callers run it with asyncio.to_thread."""
    signature = sign_schnorr(itemized_receipt_digest(fields), secret, aux)
    return {**fields, "signature": signature.hex()}


# ---------------------------------------------------------------- durable storage


class OrderPersistenceError(Exception):
    """The strict (settle-time) write of a pay order or its webhooks failed after its retries."""


def order_merchant_uuid(session: "PaySession", *, settled_write: bool = False) -> uuid.UUID | None:
    """The merchant UUID a session may be persisted under (None: never persisted).

    Authenticated sessions (merchant API key at creation) are the merchant's books from the start (demo test orders
    included, labelled). An UNauthenticated session (the public auto.js embed: merchant_id is public) is persisted
    only once SETTLED by a REAL direct-KAS L1 payment (never demo / sandbox, never a stablecoin rail), and only if it
    paid the merchant's own registered kaspa_address (checked against the merchants table in _write_order), so a
    caller who merely knows a merchant UUID can never inject orders or webhooks into that merchant's books.
    merchant_id must be a UUID."""
    if not session.merchant_authenticated and not (
        settled_write
        and session.status == "settled"
        and not session.demo
        and session.settlement_asset in ("KAS", "KUSDT")
        and session.settlement_mode == SETTLEMENT_MODE_L1
        and session.kas_tx_id is not None
    ):
        return None
    try:
        return uuid.UUID(session.merchant_id)
    except ValueError:
        return None


def _same_address(left: str | None, right: str | None) -> bool:
    return left is not None and right is not None and left.strip().lower() == right.strip().lower()


def _dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _order_values(session: "PaySession") -> dict[str, Any]:
    rate = Decimal(session.kas_usd_rate)
    amount = Decimal(session.amount_usd)
    figures = pay_figures(session.quoted_sompi, amount, rate)
    created = datetime.fromisoformat(session.created_at)
    return {
        "order_id": session.order_id,
        "invoice_id": session.invoice_id,
        "status": session.status,
        "reconciliation_status": session.reconciliation_status,
        "demo": session.demo,
        "merchant_authenticated": session.merchant_authenticated,
        "settlement_asset": session.settlement_asset,
        "settlement_chain": session.settlement_chain,
        "rail": session.rail,
        "settlement_address": session.settlement_address,
        "deposit_address": session.deposit_address,
        "amount_usd": amount,
        "gross_sompi": session.quoted_sompi,
        "kas_usd_rate": rate,
        "platform_fee_sompi": figures.platform_fee_sompi,
        "platform_fee_usd": figures.platform_fee_usd,
        "net_settlement_sompi": figures.net_settlement_sompi,
        "net_settlement_usd": figures.net_settlement_usd,
        "line_items": None
        if session.line_items is None
        else [item.model_dump(mode="json") for item in session.line_items],
        "customer_refund_address": session.customer_refund_address,
        "payer_address": session.payer_address,
        "kas_tx_id": session.kas_tx_id,
        "settlement_tx_hash": session.settlement_tx_hash,
        "settlement_mode": session.settlement_mode,
        "receipt_id": session.receipt_id or receipt_id_for(session.session_id),
        "receipt_proof": session.receipt,
        "itemized_receipt": session.itemized_receipt,
        "rate_locked_at": _dt(session.rate_locked_at) or created,
        "rate_expires_at": _dt(session.rate_expires_at) or datetime.fromisoformat(session.expires_at),
        "settled_at": _dt(session.settled_at),
        "pay_link_id": None if session.pay_link_id is None else uuid.UUID(session.pay_link_id),
        "price_currency": session.fiat_currency,
        "fiat_amount": None if session.fiat_amount is None else Decimal(session.fiat_amount),
        "usd_fiat_rate": None if session.usd_fiat_rate is None else Decimal(session.usd_fiat_rate),
        "filing_currency": session.filing_currency,
        "kas_filing_rate_at_sale": (
            None if session.kas_filing_rate_at_sale is None else Decimal(session.kas_filing_rate_at_sale)
        ),
    }


_MUTABLE_FIELDS: Final = (
    "status",
    "reconciliation_status",
    "payer_address",
    "kas_tx_id",
    "settlement_tx_hash",
    "settlement_mode",
    "receipt_proof",
    "itemized_receipt",
    "settled_at",
)


def order_event_data(session: "PaySession") -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "order_id": session.order_id,
        "invoice_id": session.invoice_id,
        "network": session.network,
        "status": session.status,
        "reconciliation_status": session.reconciliation_status,
        "rail": session.rail,
        "demo": session.demo,
        "merchant_authenticated": session.merchant_authenticated,
        "amount_usd": session.amount_usd,
        "kas_amount": kas_str(session.quoted_sompi),
        "gross_sompi": session.quoted_sompi,
        "kas_usd_rate": session.kas_usd_rate,
        "platform_fee_sompi": session.platform_fee_sompi,
        "net_settlement_sompi": session.net_settlement_sompi,
        "kas_tx_id": session.kas_tx_id,
        "settlement_tx_hash": session.settlement_tx_hash,
        "settlement_mode": session.settlement_mode,
        "receipt_id": session.receipt_id,
        "payer_address": session.payer_address,
        "settled_at": session.settled_at,
    }


def not_stablecoin_settled() -> ColumnElement[bool]:
    """Guard of the checkout upsert: an order already settled through a Wave 4B stablecoin settlement is never
    overwritten by a direct-KAS checkout write (status, reconciliation_status, kas_tx_id, ... are preserved)."""
    return and_(
        PayOrder.status != STABLECOIN_SETTLED,
        or_(PayOrder.reconciliation_status.is_(None), PayOrder.reconciliation_status != STABLECOIN_SETTLED),
    )


async def _write_order(
    maker: async_sessionmaker[AsyncSession], session: "PaySession", merchant_uuid: uuid.UUID, events: Sequence[str]
) -> bool:
    """One transaction: the merchant must exist, then upsert the order and queue its events. False: unknown merchant."""
    values = _order_values(session)
    statement = pg_insert(PayOrder).values(
        id=uuid.uuid4(), session_id=session.session_id, merchant_id=merchant_uuid, **values
    )
    statement = statement.on_conflict_do_update(
        index_elements=["session_id"],
        set_={**{name: statement.excluded[name] for name in _MUTABLE_FIELDS}, "updated_at": func.now()},
        where=and_(PayOrder.merchant_id == merchant_uuid, not_stablecoin_settled()),
    )
    async with maker() as db:
        registered = (
            await db.execute(select(Merchant.kaspa_address).where(Merchant.id == merchant_uuid))
        ).one_or_none()
        if registered is None:
            return False
        if not session.merchant_authenticated and (
            registered[0] is None or not _same_address(session.settlement_address, registered[0])
        ):
            # An unauthenticated session paying anyone but the merchant's own address is not that merchant's order.
            return False
        await db.execute(statement)
        await db.flush()
        stored = (
            await db.execute(
                select(PayOrder.status, PayOrder.reconciliation_status).where(PayOrder.session_id == session.session_id)
            )
        ).one_or_none()
        if stored is not None and STABLECOIN_SETTLED in stored and session.reconciliation_status != STABLECOIN_SETTLED:
            # The order was settled through a stablecoin settlement: the upsert above left it untouched, and this
            # direct-KAS write must not queue pay.* events that contradict it either.
            logger.warning("KasGate Pay order %s is stablecoin-settled; checkout write ignored", session.session_id)
            await db.commit()
            return False
        data = order_event_data(session)
        for event_type in events:
            await enqueue_pay_events(
                db,
                merchant_id=merchant_uuid,
                event_type=event_type,
                data=data,
                source_id=f"{session.session_id}:{event_type}",
            )
        if session.pay_link_id is not None and session.status == "settled":
            outcome = await claim_single_use_link(db, session.pay_link_id, session.session_id)
            if outcome == "already_claimed":
                await db.rollback()
                raise PayLinkAlreadyCompletedError(session.pay_link_id)
        await db.commit()
    return True


STABLECOIN_SETTLED: Final = "stablecoin_settled"


async def persist_order(
    maker: async_sessionmaker[AsyncSession],
    session: "PaySession",
    events: Sequence[str] = (),
    *,
    strict: bool = False,
) -> bool:
    """Upsert the session into pay_orders and queue `events` in the same transaction; returns whether a row was written.

    Default (create/pending): best effort, never raises (the Redis session stays the source of truth for the buyer).
    `strict` (the settle-time write): the session is persisted if its merchant is registered (see order_merchant_uuid),
    the write is attempted PERSIST_ATTEMPTS times, and OrderPersistenceError is raised when the database keeps failing,
    so the caller can refuse to mark the session settled. A session that is simply not persistable returns False.

    Refund totals are never touched here (only the refund confirm moves them, under a row lock)."""
    merchant_uuid = order_merchant_uuid(session, settled_write=strict)
    if merchant_uuid is None:
        return False
    attempts = PERSIST_ATTEMPTS if strict else 1
    for attempt in range(attempts):
        try:
            return await _write_order(maker, session, merchant_uuid, events)
        except PayLinkAlreadyCompletedError:
            raise
        except Exception:
            logger.exception("could not persist KasGate Pay order %s (attempt %d)", session.session_id, attempt + 1)
        if attempt + 1 < attempts:
            await asyncio.sleep(PERSIST_RETRY_DELAY_SECONDS)
    if strict:
        raise OrderPersistenceError(session.session_id)
    return False


# ---------------------------------------------------------------- Pay v2 plain-language webhook events

EVENT_PAYMENT_DETECTED: Final = "payment.detected"
EVENT_PAYMENT_CONFIRMED: Final = "payment.confirmed"
EVENT_SETTLEMENT_COMPLETED: Final = "settlement.completed"
EVENT_PAYMENT_EXPIRED: Final = "payment.expired"
# Legacy pay.* event -> the Pay v2 events announced for the same transition (delivered only to subscribers of each).
V2_EVENT_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    EVENT_KAS_CONFIRMED: (EVENT_PAYMENT_DETECTED, EVENT_PAYMENT_CONFIRMED),
    EVENT_RECONCILED: (EVENT_SETTLEMENT_COMPLETED,),
    EVENT_STABLECOIN_SETTLED: (EVENT_PAYMENT_CONFIRMED, EVENT_SETTLEMENT_COMPLETED),
}
# A stablecoin buyer's bound Kaspa txid is "payment detected"; it is confirmed only once the payout is verified.
STABLECOIN_BOUND_ALIASES: Final[tuple[str, ...]] = (EVENT_PAYMENT_DETECTED,)


async def enqueue_pay_events(
    db: AsyncSession,
    *,
    merchant_id: uuid.UUID,
    event_type: str,
    data: dict[str, Any],
    source_id: str,
    aliases: tuple[str, ...] | None = None,
) -> None:
    """Queue a legacy pay.* event exactly as before, then its Pay v2 equivalents, each with its own deterministic id."""
    from app.pay_phase_c import dispatch_offramp_hook_if_eligible

    await enqueue_event(db, merchant_id=merchant_id, event_type=event_type, data=data, source_id=source_id)
    emitted_aliases = V2_EVENT_ALIASES.get(event_type, ()) if aliases is None else aliases
    for alias in emitted_aliases:
        await enqueue_event(
            db,
            merchant_id=merchant_id,
            event_type=alias,
            data={**data, "legacy_event_type": event_type},
            source_id=source_id,
        )
    offramp_triggers = (event_type, *emitted_aliases)
    for trigger in offramp_triggers:
        if trigger in (EVENT_PAYMENT_CONFIRMED, EVENT_SETTLEMENT_COMPLETED):
            await dispatch_offramp_hook_if_eligible(
                db,
                merchant_id=merchant_id,
                trigger_event=trigger,
                data=data,
                source_id=source_id,
            )


class PayLinkAlreadyCompletedError(Exception):
    """A second payment tried to settle an order of a single-use payment link that another session already completed."""

    def __init__(self, pay_link_id: str) -> None:
        super().__init__(pay_link_id)
        self.pay_link_id = pay_link_id


async def claim_single_use_link(
    db: AsyncSession, pay_link_id: uuid.UUID | str, session_id: str
) -> Literal["claimed", "already_claimed", "reusable", "missing"]:
    """Inside the caller's transaction: claim a single-use link for `session_id`, exactly once.

    The link row is locked (FOR UPDATE), so concurrent settlements of sessions opened from the same link are
    serialised. "already_claimed": another session already completed it (the caller must refuse to settle).
    A repeated claim by the SAME session (a retried settle-time write) succeeds.
    """
    link_uuid = pay_link_id if isinstance(pay_link_id, uuid.UUID) else uuid.UUID(str(pay_link_id))
    link = (await db.execute(select(PayLink).where(PayLink.id == link_uuid).with_for_update())).scalar_one_or_none()
    if link is None:
        return "missing"
    if link.reusable:
        return "reusable"
    if link.completed_at is None:
        link.completed_at = datetime.now(UTC)
        link.completed_session_id = session_id
        link.updated_at = datetime.now(UTC)
        await db.flush()
        return "claimed"
    if link.completed_session_id == session_id:
        return "claimed"
    return "already_claimed"


async def single_use_link_completed_by_other(
    maker: async_sessionmaker[AsyncSession], pay_link_id: str | None, session_id: str
) -> bool:
    """Read-only pre-check before settling: True when the session's single-use link was completed by another
    session. Raises on database errors (callers fail closed)."""
    if pay_link_id is None:
        return False
    async with maker() as db:
        link = await db.get(PayLink, uuid.UUID(pay_link_id))
    if link is None or link.reusable or link.completed_at is None:
        return False
    return link.completed_session_id != session_id


async def complete_single_use_link(db: AsyncSession, pay_link_id: uuid.UUID | str | None) -> bool:
    """Inside the caller's transaction: complete a single-use payment link exactly once. The conditional UPDATE locks
    the row, so of concurrent confirmations of sessions opened from the same link only the first completes it."""
    if pay_link_id is None:
        return False
    link_uuid = pay_link_id if isinstance(pay_link_id, uuid.UUID) else uuid.UUID(str(pay_link_id))
    result = await db.execute(
        update(PayLink)
        .where(PayLink.id == link_uuid, PayLink.reusable.is_(False), PayLink.completed_at.is_(None))
        .values(completed_at=func.now(), updated_at=func.now())
        .returning(PayLink.id)
    )
    return result.first() is not None


async def complete_link_for_session(
    maker: async_sessionmaker[AsyncSession], pay_link_id: str | None, session_id: str
) -> bool:
    """After a payment confirmed (covers sessions whose order row is not persisted): claim the single-use link for
    this session. Returns False ONLY when another session already completed it. Database errors propagate, so the
    caller fails closed instead of silently accepting a second settlement."""
    if pay_link_id is None:
        return True
    async with maker.begin() as db:
        return await claim_single_use_link(db, pay_link_id, session_id) != "already_claimed"


# ---------------------------------------------------------------- Wave 4B stablecoin settlements


def stablecoin_order_event_data(order: PayOrder, settlement: StablecoinSettlement) -> dict[str, Any]:
    """pay.kas_confirmed / pay.stablecoin_settled payload of a swap-settled order: the order fields every pay.* event
    carries plus the stablecoin_settlement block (3 hashes). KAS-native payloads (order_event_data) are unchanged."""
    return {
        "session_id": order.session_id,
        "order_id": order.order_id,
        "invoice_id": order.invoice_id,
        "network": settlement.network,
        "status": order.status,
        "reconciliation_status": order.reconciliation_status,
        "rail": settlement.rail,
        "demo": order.demo,
        "merchant_authenticated": order.merchant_authenticated,
        "amount_usd": usd_str(order.amount_usd),
        "kas_tx_id": settlement.buyer_kas_txid,
        "settlement_tx_hash": settlement.merchant_stablecoin_tx_hash,
        "receipt_id": order.receipt_id,
        "settled_at": None if settlement.settled_at is None else settlement.settled_at.isoformat(),
        "stablecoin_settlement": stablecoin_settlement_block(settlement),
    }


async def mark_order_stablecoin_settled(
    db: AsyncSession, order: PayOrder, settlement: StablecoinSettlement, *, settled_at: datetime | None = None
) -> bool:
    """Inside the caller's transaction: a still-pending order becomes settled / stablecoin_settled with the buyer's
    Kaspa txid and the merchant's stablecoin payout hash. Returns False when the order was no longer pending."""
    mode = SETTLEMENT_MODE_SANDBOX if settlement.provider == "mock" else SETTLEMENT_MODE_L1
    result = await db.execute(
        update(PayOrder)
        .where(PayOrder.id == order.id, PayOrder.status == "pending")
        .values(
            status="settled",
            reconciliation_status="stablecoin_settled",
            kas_tx_id=settlement.buyer_kas_txid,
            settlement_tx_hash=settlement.merchant_stablecoin_tx_hash,
            settlement_mode=mode,
            settled_at=settlement.settled_at if settled_at is None else settled_at,
            updated_at=func.now(),
        )
        .returning(PayOrder.id)
    )
    return result.scalar_one_or_none() is not None


async def enqueue_payment_expired(
    maker: async_sessionmaker[AsyncSession],
    *,
    merchant_id: str,
    session_id: str,
    expires_at: str,
    data: dict[str, Any],
) -> None:
    """payment.expired for an unpaid checkout whose quote expired; idempotent per session and quote window."""
    try:
        merchant_uuid = uuid.UUID(merchant_id)
    except ValueError:
        return
    try:
        async with maker() as db:
            if (await db.execute(select(Merchant.id).where(Merchant.id == merchant_uuid))).first() is None:
                return
            await enqueue_event(
                db,
                merchant_id=merchant_uuid,
                event_type=EVENT_PAYMENT_EXPIRED,
                data=data,
                source_id=f"{session_id}:{EVENT_PAYMENT_EXPIRED}:{expires_at}",
            )
            await db.commit()
    except Exception:
        logger.warning("could not queue payment.expired for %s", session_id, exc_info=True)
