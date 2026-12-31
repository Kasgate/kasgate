"""Buyer tax receipt download and unified order view (public, read-only, settled orders only).

* GET /v1/pay/receipts/{session_id}      the settled order as a tax-ready JSON receipt
* GET /v1/pay/receipts/{session_id}/csv  the same receipt as RFC 4180 CSV, one row per line item

Both are public by capability id (the unguessable `pay_` + 32 hex session id), IP rate-limited, and always
`Cache-Control: no-store`. A malformed id, an unknown session and any order that is not settled all answer the same
404, so an unpaid checkout is never exposed. The durable Postgres `pay_orders` row is read first (with its merchant
display name, payment link title and stablecoin settlement); a settled Redis session is used only when no row exists.

Nothing here names a settlement provider or exposes merchant contact details, refund addresses or internal fields.
Explorer links come from the canonical helpers shared with the merchant order payload (`app.pay_ops`).
"""

import csv
import io
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.deps import get_redis, get_sessionmaker
from app.models import PAY_REFUND_COMPLETED, Merchant, PayLink, PayOrder, PayRefund, StablecoinSettlement
from app.pay_checkout import NO_STORE, PaySession, session_key
from app.pay_ops import (
    csv_safe,
    gateway_public_origin,
    kaspa_explorer_url,
    keys_verification_url,
    payout_explorer_url,
    verified_payout_hash,
)
from app.pay_orders import kas_str, receipt_id_for, usd_str
from app.security import RateLimit, limit_by_ip

logger = logging.getLogger("kasgate.pay.buyer_receipts")

router = APIRouter(prefix="/v1/pay", tags=["pay"])

RATE_LIMIT_BUYER_TAX_RECEIPT: Final = RateLimit("buyer_tax_receipt", "rl_buyer_tax_receipt_per_minute", 60)
SESSION_ID_RE: Final = re.compile(r"pay_[0-9a-f]{32}")
DEFAULT_ITEM_NAME: Final = "KasGate Pay purchase"
CSV_COLUMNS: Final[tuple[str, ...]] = (
    "session_id",
    "order_id",
    "invoice_id",
    "receipt_id",
    "merchant_name",
    "network",
    "settled_at_utc",
    "item_name",
    "sku",
    "quantity",
    "unit_price_usd",
    "line_total_usd",
    "order_total_usd",
    "kas_amount",
    "locked_kas_usd_rate",
    "rate_locked_at_utc",
    "kaspa_input_txid",
    "kaspa_explorer_url",
    "payout_asset",
    "payout_chain",
    "payout_tx_hash",
    "payout_explorer_url",
    "bip340_key_id",
    "bip340_signature",
    "keys_verification_url",
)
_STABLECOIN_CHAINS: Final = ("base", "bnb", "solana")


@dataclass(frozen=True)
class _Record:
    """One settled order, normalised from the Postgres row or the Redis session."""

    session_id: str
    order_id: str | None
    invoice_id: str | None
    receipt_id: str | None
    network: str
    merchant_name: str
    created_at: str | None
    settled_at: str | None
    rate_locked_at: str | None
    amount_usd: Decimal
    gross_sompi: int
    kas_usd_rate: Decimal
    platform_fee_sompi: int
    platform_fee_usd: Decimal
    net_settlement_sompi: int
    net_settlement_usd: Decimal
    settlement_asset: str
    settlement_chain: str
    rail: str
    line_items: list[Any] | None
    item_name: str | None
    sku: str | None
    kaspa_txid: str | None
    demo: bool
    receipt_proof: dict[str, Any] | None
    payout_tx_hash: str | None
    payout_status: str | None
    refund_status: str = "none"
    refunds: tuple[dict[str, Any], ...] = ()
    fiat_currency: str | None = None
    fiat_amount: Decimal | None = None
    usd_fiat_rate: Decimal | None = None
    settlement_currency: str | None = None
    settlement_currency_note: str | None = None


def _stable_units(usd: Decimal) -> int:
    """USD value of a stablecoin refund as integer 6 decimal base units, exact."""
    numerator, denominator = Decimal(usd).as_integer_ratio()
    units, remainder = divmod(abs(numerator) * 1_000_000, denominator)
    if remainder:
        raise ValueError("refund amount has more than 6 decimal places")
    return units


def refund_summary(order: PayOrder, refunds: Sequence[PayRefund]) -> tuple[str, tuple[dict[str, Any], ...]]:
    """Public refund status and completed refunds of an order.

    Status is "none", "partial", or "full" (completed refunds cover the order total). Each listed refund carries
    its asset base units: sompi for KAS, millionths for USDC and USDT. Recipient addresses are never included.
    """
    done = [r for r in refunds if r.status == PAY_REFUND_COMPLETED]
    if not done:
        return "none", ()
    sompi = sum(r.refund_sompi for r in done)
    usd = sum((Decimal(r.refund_usd) for r in done), Decimal("0"))
    full = sompi >= order.gross_sompi or usd >= Decimal(order.amount_usd)
    items = tuple(
        {
            "refund_id": r.refund_id,
            "status": r.status,
            "asset": r.asset,
            "chain": r.chain,
            "amount_base_units": str(r.refund_sompi if r.asset == "KAS" else _stable_units(Decimal(r.refund_usd))),
            "txid": r.tx_hash,
            "completed_at": _iso(r.completed_at),
        }
        for r in done
    )
    return ("full" if full else "partial"), items


class _NotFound(Exception):
    pass


class _Unavailable(Exception):
    pass


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _iso_text(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return _iso(datetime.fromisoformat(value))
    except ValueError:
        return value


def _usd(value: object) -> str:
    return usd_str(Decimal(str(value)))


def _not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "receipt_not_found"}, headers=NO_STORE)


def _unavailable() -> JSONResponse:
    return JSONResponse(status_code=503, content={"error": "service_unavailable"}, headers=NO_STORE)


# ---------------------------------------------------------------- loading


async def _redis_session(redis: Redis, session_id: str) -> PaySession | None:
    try:
        raw = await redis.get(session_key(session_id))
    except RedisError:
        raise _Unavailable from None
    if raw is None:
        return None
    try:
        return PaySession.model_validate_json(raw)
    except ValueError:
        logger.warning("stored KasGate Pay session %s is malformed", session_id)
        return None


async def _merchant_name_of(db: AsyncSession, merchant_id: str) -> str | None:
    try:
        merchant_uuid = uuid.UUID(merchant_id)
    except ValueError:
        return None
    name = await db.scalar(select(Merchant.display_name).where(Merchant.id == merchant_uuid))
    return None if name is None else str(name)


async def _link_title_of(db: AsyncSession, link_id: str | None) -> str | None:
    if not link_id:
        return None
    try:
        link_uuid = uuid.UUID(link_id)
    except ValueError:
        return None
    title = await db.scalar(select(PayLink.title).where(PayLink.id == link_uuid))
    return None if title is None else str(title)


def _from_order(
    order: PayOrder,
    display_name: str | None,
    link_title: str | None,
    settlement: StablecoinSettlement | None,
    session: PaySession | None,
    network: str,
) -> _Record:
    stable = order.settlement_asset != "KAS"
    if settlement is not None:
        kaspa_txid = settlement.buyer_kas_txid or order.kas_tx_id
        payout_hash = verified_payout_hash(settlement)
        payout_status: str | None = settlement.status
        proof = order.receipt_proof or settlement.receipt_proof
    else:
        kaspa_txid = order.kas_tx_id
        payout_hash = order.settlement_tx_hash if stable else None
        payout_status = "settled" if stable else None
        proof = order.receipt_proof
    item_name = session.item_name if session is not None else None
    if not item_name and link_title:
        item_name = link_title
    return _Record(
        session_id=order.session_id,
        order_id=order.order_id,
        invoice_id=order.invoice_id,
        receipt_id=order.receipt_id,
        network=network,
        merchant_name=display_name or "",
        created_at=_iso(order.created_at),
        settled_at=_iso(order.settled_at),
        rate_locked_at=_iso(order.rate_locked_at),
        amount_usd=Decimal(order.amount_usd),
        gross_sompi=order.gross_sompi,
        kas_usd_rate=Decimal(order.kas_usd_rate),
        platform_fee_sompi=order.platform_fee_sompi,
        platform_fee_usd=Decimal(order.platform_fee_usd),
        net_settlement_sompi=order.net_settlement_sompi,
        net_settlement_usd=Decimal(order.net_settlement_usd),
        settlement_asset=order.settlement_asset,
        settlement_chain=order.settlement_chain,
        rail=order.rail,
        line_items=order.line_items,
        item_name=item_name,
        sku=session.sku if session is not None else None,
        kaspa_txid=kaspa_txid,
        demo=order.demo,
        receipt_proof=proof,
        payout_tx_hash=payout_hash,
        payout_status=payout_status,
        fiat_currency=order.price_currency,
        fiat_amount=None if order.fiat_amount is None else Decimal(order.fiat_amount),
        usd_fiat_rate=None if order.usd_fiat_rate is None else Decimal(order.usd_fiat_rate),
        settlement_currency=None
        if order.price_currency is None
        else ("USD" if order.settlement_asset != "KAS" else "KAS"),
        settlement_currency_note=None
        if order.price_currency is None
        else (
            "This rail settles in USD-pegged stablecoins. A price in another currency is converted to USD "
            "at the locked exchange rate, and the stablecoin amount is that USD value."
            if order.settlement_asset != "KAS"
            else "This rail settles in KAS."
        ),
    )


def _from_session(session: PaySession, display_name: str | None, link_title: str | None) -> _Record:
    stable = session.settlement_asset != "KAS"
    gross = session.quoted_sompi
    fee_sompi = session.platform_fee_sompi or 0
    net_sompi = session.net_settlement_sompi if session.net_settlement_sompi is not None else gross - fee_sompi
    amount = Decimal(session.amount_usd)
    rate = Decimal(session.kas_usd_rate)
    fee_usd = Decimal(session.platform_fee_usd) if session.platform_fee_usd is not None else Decimal("0")
    net_usd = Decimal(session.net_settlement_usd) if session.net_settlement_usd is not None else amount - fee_usd
    checkout = session.stablecoin_settlement
    if stable:
        payout_hash: str | None = None
        if checkout is not None:
            payout_hash = checkout.merchant_stablecoin_tx_hash
        elif session.payout is not None:
            payout_hash = session.payout.payout_tx_ref
        payout_hash = payout_hash or session.settlement_tx_hash
        payout_status: str | None = "finished" if checkout is not None else "settled"
    else:
        payout_hash = None
        payout_status = None
    line_items: list[Any] | None = (
        None if session.line_items is None else [item.model_dump(mode="json") for item in session.line_items]
    )
    item_name = session.item_name or link_title
    return _Record(
        session_id=session.session_id,
        order_id=session.order_id,
        invoice_id=session.invoice_id,
        receipt_id=session.receipt_id or receipt_id_for(session.session_id),
        network=session.network,
        merchant_name=display_name or session.merchant_id,
        created_at=_iso_text(session.created_at),
        settled_at=_iso_text(session.settled_at),
        rate_locked_at=_iso_text(session.rate_locked_at),
        amount_usd=amount,
        gross_sompi=gross,
        kas_usd_rate=rate,
        platform_fee_sompi=fee_sompi,
        platform_fee_usd=fee_usd,
        net_settlement_sompi=net_sompi,
        net_settlement_usd=net_usd,
        settlement_asset=session.settlement_asset,
        settlement_chain=session.settlement_chain,
        rail=session.rail,
        line_items=line_items,
        item_name=item_name,
        sku=session.sku,
        kaspa_txid=session.kas_tx_id or session.txid,
        demo=session.demo,
        receipt_proof=session.receipt,
        payout_tx_hash=payout_hash,
        payout_status=payout_status,
        fiat_currency=session.fiat_currency,
        fiat_amount=None if session.fiat_amount is None else Decimal(session.fiat_amount),
        usd_fiat_rate=None if session.usd_fiat_rate is None else Decimal(session.usd_fiat_rate),
        settlement_currency=session.settlement_currency,
        settlement_currency_note=session.settlement_currency_note,
    )


async def _load_settled(session_id: str, redis: Redis, maker: async_sessionmaker[AsyncSession]) -> _Record:
    """The settled order for `session_id`; raises _NotFound for malformed, unknown or non-settled ids."""
    if SESSION_ID_RE.fullmatch(session_id) is None:
        raise _NotFound
    network = get_settings().kaspa_network
    try:
        async with maker() as db:
            row = (
                await db.execute(
                    select(PayOrder, Merchant.display_name, PayLink.title, StablecoinSettlement)
                    .join(Merchant, Merchant.id == PayOrder.merchant_id)
                    .outerjoin(PayLink, PayLink.id == PayOrder.pay_link_id)
                    .outerjoin(StablecoinSettlement, StablecoinSettlement.pay_order_id == PayOrder.id)
                    .where(PayOrder.session_id == session_id)
                )
            ).first()
            if row is not None:
                order, display_name, link_title, settlement = row
                if order.status != "settled":
                    raise _NotFound
                # Best effort only: the Redis copy adds item_name / sku, which pay_orders does not store.
                try:
                    session = await _redis_session(redis, session_id)
                except _Unavailable:
                    session = None
                refunds = (
                    (
                        await db.execute(
                            select(PayRefund)
                            .where(PayRefund.pay_order_id == order.id, PayRefund.status == PAY_REFUND_COMPLETED)
                            .order_by(PayRefund.completed_at, PayRefund.refund_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                status, items = refund_summary(order, list(refunds))
                return replace(
                    _from_order(order, display_name, link_title, settlement, session, network),
                    refund_status=status,
                    refunds=items,
                )
            session = await _redis_session(redis, session_id)
            if session is None or session.status != "settled":
                raise _NotFound
            display_name = await _merchant_name_of(db, session.merchant_id)
            link_title = await _link_title_of(db, session.pay_link_id)
            return _from_session(session, display_name, link_title)
    except SQLAlchemyError:
        logger.exception("buyer tax receipt lookup for %s failed", session_id)
        raise _Unavailable from None


# ---------------------------------------------------------------- rendering


def _line_items(record: _Record) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in record.line_items or []:
        if not isinstance(raw, dict):
            continue
        try:
            quantity = int(raw.get("quantity", 1))
            unit = Decimal(str(raw.get("unit_usd", raw.get("unit_price_usd", "0"))))
        except (TypeError, ValueError, InvalidOperation):
            continue
        sku = raw.get("sku")
        items.append(
            {
                "name": str(raw.get("name") or DEFAULT_ITEM_NAME),
                "quantity": quantity,
                "unit_price_usd": _usd(unit),
                "total_usd": _usd(unit * quantity),
                "sku": sku if isinstance(sku, str) else None,
            }
        )
    if items:
        return items
    total = _usd(record.amount_usd)
    return [
        {
            "name": record.item_name or DEFAULT_ITEM_NAME,
            "quantity": 1,
            "unit_price_usd": total,
            "total_usd": total,
            "sku": record.sku,
        }
    ]


def _signed_receipt(record: _Record, kaspa_txid_valid: bool) -> dict[str, Any]:
    keys_url = keys_verification_url()
    proof = record.receipt_proof if isinstance(record.receipt_proof, dict) else None
    signature = proof.get("gateway_signature") if proof is not None else None
    if proof is None or not isinstance(signature, str) or not signature:
        return {
            "signed": False,
            "receipt_id": record.receipt_id,
            "key_id": None,
            "signature": None,
            "keys_url": keys_url,
            "receipt_url": None,
            "proof": None,
        }
    key_id = proof.get("key_id")
    receipt_url: str | None = None
    if not record.demo and kaspa_txid_valid and record.kaspa_txid is not None:
        receipt_url = f"{gateway_public_origin()}/v1/receipts/{record.kaspa_txid.lower()}"
    return {
        "signed": True,
        "receipt_id": record.receipt_id,
        "key_id": key_id if isinstance(key_id, str) else None,
        "signature": signature,
        "keys_url": keys_url,
        "receipt_url": receipt_url,
        "proof": proof,
    }


def receipt_payload(record: _Record) -> dict[str, Any]:
    kaspa_url = kaspa_explorer_url(record.kaspa_txid, record.network)
    kaspa_txid = record.kaspa_txid.lower() if kaspa_url is not None and record.kaspa_txid is not None else None
    payout: dict[str, Any] | None = None
    if record.settlement_asset != "KAS" and record.settlement_chain in _STABLECOIN_CHAINS:
        payout = {
            "asset": record.settlement_asset,
            "chain": record.settlement_chain,
            "tx_hash": record.payout_tx_hash,
            "explorer_url": payout_explorer_url(record.settlement_chain, record.payout_tx_hash),
            "status": record.payout_status or "settled",
        }
    payload: dict[str, Any] = {
        "session_id": record.session_id,
        "order_id": record.order_id,
        "invoice_id": record.invoice_id,
        "receipt_id": record.receipt_id,
        "network": record.network,
        "status": "settled",
        "merchant_name": record.merchant_name,
        "created_at": record.created_at,
        "settled_at": record.settled_at,
        "rate_locked_at": record.rate_locked_at,
        "amount_usd": _usd(record.amount_usd),
        "kas_amount": kas_str(record.gross_sompi),
        "gross_sompi": record.gross_sompi,
        "kas_usd_rate": format(record.kas_usd_rate, "f"),
        "platform_fee_kas": kas_str(record.platform_fee_sompi),
        "platform_fee_usd": _usd(record.platform_fee_usd),
        "net_settlement_kas": kas_str(record.net_settlement_sompi),
        "net_settlement_usd": _usd(record.net_settlement_usd),
        "settlement_asset": record.settlement_asset,
        "settlement_chain": record.settlement_chain,
        "rail": record.rail,
        "line_items": _line_items(record),
        "kaspa_input_tx": {"txid": kaspa_txid, "explorer_url": kaspa_url},
        "payout_tx": payout,
        "signed_receipt": _signed_receipt(record, kaspa_url is not None),
        "refund_status": record.refund_status,
        "refunds": [dict(item) for item in record.refunds],
    }
    if record.fiat_currency is not None:
        from app.fiat_fx import fiat_str

        payload["fiat_currency"] = record.fiat_currency
        payload["fiat_amount"] = (
            None if record.fiat_amount is None else fiat_str(record.fiat_amount, record.fiat_currency)
        )
        payload["usd_fiat_rate"] = None if record.usd_fiat_rate is None else format(record.usd_fiat_rate, "f")
        payload["settlement_currency"] = record.settlement_currency
        payload["settlement_currency_note"] = record.settlement_currency_note
    return payload


def _cell(value: object) -> str:
    return csv_safe("" if value is None else value)


def receipt_csv(payload: dict[str, Any]) -> str:
    signed = payload["signed_receipt"]
    kaspa = payload["kaspa_input_tx"]
    payout = payload["payout_tx"] or {}
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CSV_COLUMNS)
    for item in payload["line_items"]:
        values: list[object] = [
            payload["session_id"],
            payload["order_id"],
            payload["invoice_id"],
            payload["receipt_id"],
            payload["merchant_name"],
            payload["network"],
            payload["settled_at"],
            item["name"],
            item["sku"],
            item["quantity"],
            item["unit_price_usd"],
            item["total_usd"],
            payload["amount_usd"],
            payload["kas_amount"],
            payload["kas_usd_rate"],
            payload["rate_locked_at"],
            kaspa["txid"],
            kaspa["explorer_url"],
            payout.get("asset"),
            payout.get("chain"),
            payout.get("tx_hash"),
            payout.get("explorer_url"),
            signed["key_id"],
            signed["signature"],
            signed["keys_url"],
        ]
        writer.writerow([_cell(value) for value in values])
    return buffer.getvalue()


# ---------------------------------------------------------------- endpoints


async def _receipt_or_error(
    session_id: str, redis: Redis, maker: async_sessionmaker[AsyncSession]
) -> dict[str, Any] | JSONResponse:
    try:
        record = await _load_settled(session_id, redis, maker)
    except _NotFound:
        return _not_found()
    except _Unavailable:
        return _unavailable()
    return receipt_payload(record)


_RECEIPT_OPENAPI_DESCRIPTION = (
    "The response includes refund_status (none, partial or full) and refunds, a list of completed refunds ordered by "
    "completion time. Each refund has refund_id, status (completed), asset (KAS, USDC or USDT), chain (kaspa, base or"
    " bnb), amount_base_units (integer string: sompi for KAS, millionths for USDC and USDT), txid and completed_at "
    "(ISO 8601 UTC). Refunds awaiting payout and recipient addresses are never included."
)
_RECEIPT_OPENAPI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": True,
    "properties": {
        "refund_status": {
            "type": "string",
            "enum": ["none", "partial", "full"],
            "description": (
                "Refund state from completed refunds only: none when no refund is completed, partial when some value "
                "is refunded, and full when completed refunds cover the order total in KAS or in USD."
            ),
        },
        "refunds": {
            "type": "array",
            "description": (
                "Completed refunds, ordered by completion time. Empty when there are no completed refunds. Refunds "
                "awaiting payout are not listed. Recipient addresses are never included."
            ),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "refund_id": {
                        "type": "string",
                        "pattern": "^rfd_[0-9a-f]{32}$",
                        "description": "Refund identifier.",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["completed"],
                        "description": "Always completed in this public list.",
                    },
                    "asset": {
                        "type": "string",
                        "enum": ["KAS", "USDC", "USDT"],
                        "description": "Asset paid to the buyer.",
                    },
                    "chain": {
                        "type": "string",
                        "enum": ["kaspa", "base", "bnb"],
                        "description": "Chain of the refund payout: kaspa for KAS, base or bnb for stablecoins.",
                    },
                    "amount_base_units": {
                        "type": "string",
                        "pattern": "^[0-9]+$",
                        "description": (
                            "Refunded amount as an integer string: sompi for KAS (8 decimals), millionths for USDC "
                            "and USDT (6 decimals)."
                        ),
                    },
                    "txid": {
                        "type": "string",
                        "description": "Payout transaction hash. A sandbox reference for a simulated TN10 refund.",
                    },
                    "completed_at": {
                        "type": "string",
                        "format": "date-time",
                        "description": "ISO 8601 UTC time when the refund completed.",
                    },
                },
                "required": ["refund_id", "status", "asset", "chain", "amount_base_units", "txid", "completed_at"],
            },
        },
        "fiat_currency": {
            "type": ["string", "null"],
            "description": "ISO 4217 currency code of the merchant price when quoted in a local currency.",
        },
        "fiat_amount": {
            "type": ["string", "null"],
            "description": "Order total in fiat_currency as a decimal string.",
        },
        "usd_fiat_rate": {
            "type": ["string", "null"],
            "description": "Locked USD per 1 unit of fiat_currency at checkout.",
        },
        "settlement_currency": {
            "type": ["string", "null"],
            "description": "Settlement currency for stablecoin rails (USD).",
        },
        "settlement_currency_note": {
            "type": ["string", "null"],
            "description": "Note explaining USD pegged stablecoin settlement when priced in non-USD fiat.",
        },
    },
    "required": ["refund_status", "refunds"],
}


@router.get(
    "/receipts/{session_id}",
    summary="Buyer tax receipt of a settled KasGate Pay order (JSON)",
    description=_RECEIPT_OPENAPI_DESCRIPTION,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_BUYER_TAX_RECEIPT))],
    responses={
        200: {
            "description": "The buyer tax receipt",
            "content": {"application/json": {"schema": _RECEIPT_OPENAPI_SCHEMA}},
        }
    },
)
async def get_buyer_tax_receipt(
    session_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    del request
    payload = await _receipt_or_error(session_id, redis, maker)
    if isinstance(payload, JSONResponse):
        return payload
    return JSONResponse(content=payload, headers=NO_STORE)


@router.get(
    "/receipts/{session_id}/csv",
    summary="Buyer tax receipt of a settled KasGate Pay order (CSV download)",
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_BUYER_TAX_RECEIPT))],
)
async def get_buyer_tax_receipt_csv(
    session_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> Response:
    del request
    payload = await _receipt_or_error(session_id, redis, maker)
    if isinstance(payload, JSONResponse):
        return payload
    return Response(
        content=receipt_csv(payload),
        media_type="text/csv; charset=utf-8",
        headers={
            **NO_STORE,
            "Content-Disposition": f'attachment; filename="kasgate-tax-receipt-{session_id}.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )
