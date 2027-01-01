"""KasGate Pay merchant ops API (Wave 3 Track A, kaspa:mainnet and testnet-10, strictly non-custodial).

Merchant-authenticated (Bearer kg_ API key or kgs_ dashboard session), scoped to the caller's own orders, and always
`Cache-Control: no-store`:

* GET  /v1/pay/orders                                        list + summary (filters: status, order_id, from_ts, to_ts)
* GET  /v1/pay/orders/{session_id}                           one order, its refunds and the itemized receipt
* POST /v1/pay/orders/{session_id}/refunds                   create a refund instruction (awaiting_payout)
* GET  /v1/pay/orders/{session_id}/refunds                   list the order's refunds
* POST /v1/pay/orders/{session_id}/refunds/{refund_id}/confirm   prove the payout, mint a signed refund receipt
* GET  /v1/pay/export.csv | /v1/pay/export.json              accounting export

Non-custodial: the gateway never holds, moves or signs funds. A refund is an INSTRUCTION (recipient, amount, payout
URI, memo) that the merchant pays from their own wallet; the gateway only verifies the merchant's KAS payout on L1
(read-only UTXO index) before recording it, on the gateway's own network (kaspa:mainnet or kaspa:testnet-10). TN10
stablecoin refunds and demo-order refunds can only be simulated (`settlement_mode: "tn10_sandbox"`), and a simulated
refund is refused on kaspa:mainnet.

Replay safety (Kyle's standing rule): a payout tx_hash is unique across all refunds (DB unique index) and is locked in
Redis (the same pay/proxy txid locks the checkout uses) BEFORE it is verified on L1; it can never be an order's own
payment txid or a gateway ledger txid either.
"""

import asyncio
import csv
import hashlib
import inspect
import io
import json
import logging
import re
import secrets
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from redis.asyncio import Redis
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bip340 import public_key_from_secret, sign_schnorr, tagged_hash
from app.config import get_settings
from app.deps import get_oracle, get_redis, get_sessionmaker
from app.models import (
    PAY_REFUND_AWAITING_PAYOUT,
    PAY_REFUND_COMPLETED,
    Merchant,
    PayOrder,
    PayRefund,
    StablecoinSettlement,
)
from app.pay_checkout import (
    NO_STORE,
    PAY_ADDRESSES,
    PayApiError,
    ValidateSettlementAddress,
    VerifyPayL1Settlement,
    _claim_txid,
    _current_daa,
    _int_field,
    _parse_body,
    _persist_txid,
    _rate,
    _reason_failure,
    _release_txid,
    _require_testnet,
    _TxidClaim,
    get_l1_verifier,
    get_pay_engine,
    get_pay_network,
    get_settlement_validator,
    kaspa_address_prefix,
    sandbox_signing_secret,
    txid_in_ledger,
)
from app.pay_orders import (
    EVENT_REFUND_COMPLETED,
    EVENT_REFUND_CREATED,
    RATE_LOCK_SECONDS,
    SETTLEMENT_MODE_L1,
    SETTLEMENT_MODE_SANDBOX,
    SOMPI_PER_KAS,
    kas_str,
    sompi_of_usd,
    usd_of_sompi,
    usd_str,
)
from app.receipts import receipt_gateway_origin, signing_secret
from app.schemas import IDEMPOTENCY_KEY_RE
from app.security import get_current_merchant
from app.webhooks import enqueue_event
from app.x402_v2 import canonical_json

logger = logging.getLogger("kasgate.pay.ops")

router = APIRouter(prefix="/v1/pay", tags=["pay"])

REFUND_RECEIPT_SCHEME: Final = "kasgate-pay-refund-receipt-v1"
REFUND_RECEIPT_TAG: Final = "KasGate-Pay-Refund-Receipt-v1"
REFUND_SANDBOX_TAG: Final = "kasgate-pay-refund-sandbox-v1"
REFUND_MEMO_PREFIX: Final = "kasgate:v1:pay-refund:"
REFUND_LOCK_PREFIX: Final = "kasgate:pay:refund:lock:"
REFUND_LOCK_TTL_SECONDS: Final = 120
REFUND_VERIFY_TIMEOUT_SECONDS: float = 30.0
REFUND_RATE_TIMEOUT_SECONDS: float = 10.0
LIST_LIMIT_MAX: Final = 200
EXPORT_ROW_LIMIT: int = 10_000
STABLECOIN_DEFAULT_CHAIN: Final = {"USDC": "base", "USDT": "bnb"}
BOOKKEEPING_COLUMNS: Final = (
    "created_at",
    "confirmed_at",
    "fiat_amount",
    "fiat_currency",
    "settlement_asset",
    "settled_amount",
    "exchange_rate_snapshot",
    "kaspa_tx_hash",
    "bookkeeping_settlement_tx_hash",
)
CSV_COLUMNS: Final = (
    "timestamp_utc",
    "session_id",
    "order_id",
    "invoice_id",
    "reconciliation_status",
    "asset_rail",
    "gross_fiat_usd",
    "kas_amount",
    "kas_usd_spot_rate",
    "platform_fee_kas",
    "platform_fee_usd",
    "net_settlement_kas",
    "net_settlement_usd",
    "kas_tx_id",
    "settlement_tx_hash",
    "receipt_id",
    "refund_count",
    "refunded_kas",
    "refunded_usd",
    "refund_tx_hashes",
    "demo",
    "merchant_authenticated",
    "settlement_mode",
    # Wave 4C 3-hash reconciliation of non-custodial stablecoin settlements (empty for KAS-native orders, except
    # buyer_kas_txid: the buyer's Kaspa txid of any paid order).
    "rail",
    "provider",
    "buyer_kas_txid",
    "swap_tx_hash",
    "merchant_stablecoin_tx_hash",
    # Pay v2 tax & bookkeeping columns (appended; earlier columns are unchanged).
    *BOOKKEEPING_COLUMNS,
    # Row type and individual refund details (appended; earlier columns are unchanged).
    "row_type",
    "refund_id",
    "refund_txid",
    "refund_kas",
    "refund_date_utc",
    # Refund amount in the asset that was refunded (appended; earlier columns are unchanged).
    "refund_asset",
    "refund_asset_amount",
    # Rate and value captured when the refund completed (appended; earlier columns are unchanged).
    "refund_kas_usd_rate",
    "refund_usd_value",
    # Filing currency per KAS, snapshotted at sale and at refund completion (appended; earlier columns unchanged).
    "filing_currency",
    "kas_filing_rate_at_sale",
    "kas_filing_rate_at_refund",
)
EXPORT_ASSETS: Final = ("ALL", "KAS", "USDC", "USDT")
_DATE_ONLY_RE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FORMULA_TRIGGERS: Final = ("=", "+", "-", "@", "\t", "\r")

_SESSION_ID_RE: Final = re.compile(r"^pay_[0-9a-f]{32}$")
_REFUND_ID_RE: Final = re.compile(r"^rfd_[0-9a-f]{32}$")
_KAS_TXID_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_KAS_AMOUNT_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,10})(\.[0-9]{1,8})?$")
_USD_AMOUNT_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,2})?$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")

OrderStatusFilter = Literal["pending", "settled", "kas_confirmed", "stablecoin_settled", "reconciled"]


# ---------------------------------------------------------------- request models


def _amount_text(value: object) -> object:
    """Accept JSON numbers too (converted exactly via their text), never booleans."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return format(Decimal(str(value)), "f")
    return value


class RefundCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    amount_kas: str | None = None
    amount_usd: str | None = None
    asset: Literal["KAS", "USDC", "USDT"] = "KAS"
    chain: Literal["kaspa", "base", "bnb"] | None = None
    recipient_address: str | None = Field(default=None, min_length=1, max_length=128)
    reason: str | None = Field(default=None, min_length=1, max_length=300)

    @field_validator("amount_kas", "amount_usd", mode="before")
    @classmethod
    def _numbers_as_text(cls, value: object) -> object:
        return _amount_text(value)

    @field_validator("amount_kas")
    @classmethod
    def _kas(cls, value: str | None) -> str | None:
        if value is not None and not _KAS_AMOUNT_RE.fullmatch(value):
            raise ValueError("must be a positive KAS amount with at most 8 decimals, e.g. '1.5'")
        return value

    @field_validator("amount_usd")
    @classmethod
    def _usd(cls, value: str | None) -> str | None:
        if value is not None and not _USD_AMOUNT_RE.fullmatch(value):
            raise ValueError("must be a positive USD amount with at most 2 decimals, e.g. '4.99'")
        return value

    @field_validator("reason")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        if value is not None and _CONTROL_RE.search(value):
            raise ValueError("must be printable text")
        return value


class RefundConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    tx_hash: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description=(
            "Payout transaction hash. KAS: 64 hexadecimal characters. Mainnet USDC and USDT: 0x followed by "
            "64 hexadecimal characters, checked with read only requests. Send tx_hash or sandbox_simulate, "
            "not both."
        ),
    )
    sandbox_simulate: bool = Field(
        default=False,
        description=(
            "Simulate the payout on TN10 only. Allowed for demo orders and TN10 stablecoin refunds; the "
            "recorded settlement_mode is tn10_sandbox. Refused on Mainnet."
        ),
    )


# ---------------------------------------------------------------- serialization


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _usd(value: Decimal) -> str:
    return usd_str(Decimal(value))


async def _filing_rate_at_refund(
    request: Request, redis: Redis, order: PayOrder, completion_rate: Decimal | None
) -> Decimal | None:
    """Filing currency per KAS at refund completion, from the filing currency snapshotted on the order."""
    if completion_rate is None or order.filing_currency is None:
        return None
    from app.fiat_fx import filing_rate, http_client_of

    return await filing_rate(redis, http_client_of(request.app.state), Decimal(completion_rate), order.filing_currency)


def refund_day_fields(refund: PayRefund) -> dict[str, str | None]:
    """Completion rate and USD value; never substitute the original checkout rate for a missing one."""
    rate = refund.refund_kas_usd_rate
    if refund.status != PAY_REFUND_COMPLETED or rate is None:
        return {"refund_kas_usd_rate": None, "refund_usd_value": None}
    with localcontext() as context:
        context.prec = 80
        rate = Decimal(rate)
        if refund.asset == "KAS":
            value = usd_of_sompi(refund.refund_sompi, rate)
        elif refund.asset in ("USDC", "USDT"):
            # Stablecoin refunds are valued one to one with USD.
            value = Decimal(refund.refund_usd)
        else:
            raise ValueError("unsupported refund asset")
        return {"refund_kas_usd_rate": format(rate, ".8f"), "refund_usd_value": _usd(value)}


async def _refund_completion_rate(request: Request, refund_id: str) -> Decimal | None:
    try:
        override = request.app.dependency_overrides.get(get_oracle)
        oracle = override() if override is not None else get_oracle(request)
        if inspect.isawaitable(oracle):
            oracle = await oracle
        rate, source = await asyncio.wait_for(_rate(oracle, allow_fallback=False), timeout=REFUND_RATE_TIMEOUT_SECONDS)
        if source != "oracle":
            raise ValueError("checkout did not return an oracle rate")
        with localcontext() as context:
            context.prec = 80
            stored = rate.quantize(Decimal("0.00000001"))
            if stored <= 0 or stored >= Decimal("1000000000000"):
                raise ValueError("oracle rate is outside the storage range")
        return stored
    except Exception as exc:
        logger.warning(
            "KAS/USD rate unavailable for refund %s; completing without a rate (%s)",
            refund_id,
            type(exc).__name__,
        )
        return None


def order_filing_fields(order: PayOrder) -> dict[str, str | None]:
    """Stored sale filing values shared by merchant JSON responses and CSV exports."""
    return {
        "filing_currency": order.filing_currency,
        "kas_filing_rate_at_sale": (
            None if order.kas_filing_rate_at_sale is None else format(Decimal(order.kas_filing_rate_at_sale), ".8f")
        ),
    }


def refund_filing_fields(refund: PayRefund, order: PayOrder) -> dict[str, str | None]:
    """Stored refund filing values shared by merchant JSON responses and CSV exports."""
    return {
        "filing_currency": order.filing_currency,
        "kas_filing_rate_at_refund": (
            None
            if refund.kas_filing_rate_at_refund is None or refund.status != PAY_REFUND_COMPLETED
            else format(Decimal(refund.kas_filing_rate_at_refund), ".8f")
        ),
    }


def refund_payload(refund: PayRefund, order: PayOrder) -> dict[str, Any]:
    return {
        "refund_id": refund.refund_id,
        "session_id": refund.session_id,
        "order_id": order.order_id,
        "invoice_id": order.invoice_id,
        "original_receipt_id": order.receipt_id,
        "status": refund.status,
        "asset": refund.asset,
        "chain": refund.chain,
        "refund_kas": kas_str(refund.refund_sompi),
        "refund_sompi": refund.refund_sompi,
        "refund_usd": _usd(refund.refund_usd),
        "recipient_address": refund.recipient_address,
        "payout_uri": refund.payout_uri,
        "memo": refund.memo,
        "reason": refund.reason,
        "tx_hash": refund.tx_hash,
        "settlement_mode": refund.settlement_mode,
        "refund_receipt": refund.refund_receipt,
        "created_at": _iso(refund.created_at),
        "completed_at": _iso(refund.completed_at),
        **refund_day_fields(refund),
        **refund_filing_fields(refund, order),
    }


def three_hash_fields(order: PayOrder, settlement: StablecoinSettlement | None) -> dict[str, Any]:
    """The 3-hash reconciliation of an order: its stablecoin settlement's rail and provider, the buyer's Kaspa txid,
    the provider's swap (payin) hash and the merchant's stablecoin payout hash (only once the payout was verified)."""
    if settlement is None:
        return {
            "rail": None,
            "provider": None,
            "buyer_kas_txid": order.kas_tx_id,
            "swap_tx_hash": None,
            "merchant_stablecoin_tx_hash": None,
        }
    return {
        "rail": settlement.rail,
        "provider": settlement.provider,
        "buyer_kas_txid": settlement.buyer_kas_txid,
        "swap_tx_hash": settlement.swap_tx_hash,
        "merchant_stablecoin_tx_hash": verified_payout_hash(settlement),
    }


def verified_payout_hash(settlement: StablecoinSettlement) -> str | None:
    """The merchant's stablecoin payout hash, only once the payout was verified on its destination chain (FINISHED).
    While the check is pending the row keeps the hash only to hold its UNIQUE slot; it is not exposed."""
    return settlement.merchant_stablecoin_tx_hash if settlement.status == "finished" else None


def stablecoin_settlement_payload(settlement: StablecoinSettlement | None) -> dict[str, Any] | None:
    if settlement is None:
        return None
    return {
        "settlement_id": str(settlement.id),
        "status": settlement.status,
        "rail": settlement.rail,
        "provider": settlement.provider,
        "swap_order_id": settlement.swap_order_id,
        "buyer_kas_txid": settlement.buyer_kas_txid,
        "swap_tx_hash": settlement.swap_tx_hash,
        "merchant_stablecoin_tx_hash": verified_payout_hash(settlement),
        "error_code": settlement.error_code,
        "settled_at": _iso(settlement.settled_at),
    }


async def _settlements_of(db: AsyncSession, order_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, StablecoinSettlement]:
    """The stablecoin settlement (at most one, UNIQUE pay_order_id) of each order: the export's left join."""
    if not order_ids:
        return {}
    rows = await db.execute(select(StablecoinSettlement).where(StablecoinSettlement.pay_order_id.in_(list(order_ids))))
    return {row.pay_order_id: row for row in rows.scalars()}


def order_payload(
    order: PayOrder,
    refunds: Sequence[PayRefund] | None = None,
    settlement: StablecoinSettlement | None = None,
    *,
    network: str,
) -> dict[str, Any]:
    hashes = three_hash_fields(order, settlement)
    payload: dict[str, Any] = {
        "session_id": order.session_id,
        "order_id": order.order_id,
        "invoice_id": order.invoice_id,
        "network": network,
        "status": order.status,
        "reconciliation_status": order.reconciliation_status,
        "demo": order.demo,
        "merchant_authenticated": order.merchant_authenticated,
        "rail": order.rail,
        "settlement_asset": order.settlement_asset,
        "settlement_chain": order.settlement_chain,
        "settlement_address": order.settlement_address,
        "deposit_address": order.deposit_address,
        "amount_usd": _usd(order.amount_usd),
        "kas_amount": kas_str(order.gross_sompi),
        "gross_sompi": order.gross_sompi,
        "kas_usd_rate": format(Decimal(order.kas_usd_rate), "f"),
        "rate_locked_at": _iso(order.rate_locked_at),
        "rate_expires_at": _iso(order.rate_expires_at),
        "rate_lock_seconds": RATE_LOCK_SECONDS,
        "platform_fee_sompi": order.platform_fee_sompi,
        "platform_fee_kas": kas_str(order.platform_fee_sompi),
        "platform_fee_usd": _usd(order.platform_fee_usd),
        "net_settlement_sompi": order.net_settlement_sompi,
        "net_settlement_kas": kas_str(order.net_settlement_sompi),
        "net_settlement_usd": _usd(order.net_settlement_usd),
        "line_items": order.line_items,
        "customer_refund_address": order.customer_refund_address,
        "payer_address": order.payer_address,
        "kas_tx_id": order.kas_tx_id,
        "settlement_tx_hash": order.settlement_tx_hash,
        "settlement_mode": order.settlement_mode,
        "receipt_id": order.receipt_id,
        "receipt_proof": order.receipt_proof,
        "itemized_receipt": order.itemized_receipt,
        "refund_count": order.refund_count,
        "refunded_sompi": order.refunded_sompi,
        "refunded_kas": kas_str(order.refunded_sompi),
        "refunded_usd": _usd(order.refunded_usd),
        "created_at": _iso(order.created_at),
        "settled_at": _iso(order.settled_at),
        # Wave 4C 3-hash reconciliation ("rail" above stays the checkout rail label, e.g. usdc:base).
        "stablecoin_rail": hashes["rail"],
        "provider": hashes["provider"],
        "buyer_kas_txid": hashes["buyer_kas_txid"],
        "swap_tx_hash": hashes["swap_tx_hash"],
        "merchant_stablecoin_tx_hash": hashes["merchant_stablecoin_tx_hash"],
        "stablecoin_settlement": stablecoin_settlement_payload(settlement),
    }
    bookkeeping = bookkeeping_fields(order, settlement)
    for name, value in bookkeeping.items():
        payload.setdefault(name, value)
    payload["payout_settlement_tx_hash"] = bookkeeping["settlement_tx_hash"]
    # Unified audit links, shared with the public buyer tax receipt (app.buyer_receipts).
    payload["kaspa_explorer_url"] = kaspa_explorer_url(bookkeeping["kaspa_tx_hash"], network)
    payload["payout_explorer_url"] = (
        payout_explorer_url(order.settlement_chain, bookkeeping["settlement_tx_hash"])
        if settlement is not None
        else None
    )
    payload["keys_url"] = keys_verification_url()
    payload.update(order_filing_fields(order))
    if refunds is not None:
        payload["refunds"] = [refund_payload(refund, order) for refund in refunds]
    return payload


# ---------------------------------------------------------------- canonical public explorer links (buyer receipts)


KEYS_PATH: Final = "/.well-known/kasgate-keys.json"
_KASPA_TXID_RE: Final = re.compile(r"[0-9a-fA-F]{64}")
_EVM_TX_HASH_RE: Final = re.compile(r"0x[0-9a-fA-F]{64}")
_SOLANA_SIGNATURE_RE: Final = re.compile(r"[1-9A-HJ-NP-Za-km-z]{64,96}")
_KASPA_EXPLORERS: Final = {
    "kaspa:mainnet": "https://explorer.kaspa.org/txs/",
    "kaspa:testnet-10": "https://explorer-tn10.kaspa.org/txs/",
}
_PAYOUT_EXPLORERS: Final = {
    "base": "https://basescan.org/tx/",
    "bnb": "https://bscscan.com/tx/",
    "solana": "https://solscan.io/tx/",
}


def kaspa_explorer_url(txid: object, network: str) -> str | None:
    """Canonical Kaspa explorer link of a 64-hex txid on `network`; None for synthetic (tn10-sandbox) or bad refs."""
    base = _KASPA_EXPLORERS.get(network)
    if base is None or not isinstance(txid, str) or _KASPA_TXID_RE.fullmatch(txid) is None:
        return None
    return base + txid.lower()


def payout_explorer_url(chain: object, tx_hash: object) -> str | None:
    """Canonical destination-chain explorer link of a stablecoin payout hash (Base / BNB 0x + 64 hex, Solana base58
    signature); None for synthetic sandbox refs, empty or malformed hashes, or an unknown chain."""
    if not isinstance(chain, str) or not isinstance(tx_hash, str):
        return None
    base = _PAYOUT_EXPLORERS.get(chain)
    if base is None:
        return None
    pattern = _SOLANA_SIGNATURE_RE if chain == "solana" else _EVM_TX_HASH_RE
    if pattern.fullmatch(tx_hash) is None:
        return None
    return base + tx_hash


def gateway_public_origin() -> str:
    """The gateway's public origin for verification links (`PUBLIC_BASE_URL`, no trailing slash)."""
    settings = get_settings()
    return receipt_gateway_origin(settings) or settings.public_base_url.strip().rstrip("/")


def keys_verification_url() -> str:
    return gateway_public_origin() + KEYS_PATH


def _json(content: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content, headers=NO_STORE)


# ---------------------------------------------------------------- queries


_EPOCH_SECONDS_RE: Final = re.compile(r"[0-9]{1,12}")
_MAX_EPOCH_SECONDS: Final = 253_402_300_799  # 9999-12-31T23:59:59Z
_MIN_TS_YEAR: Final = 1970  # after normalising to UTC (an offset can push 0001/9999 out of range)
_MAX_TS_YEAR: Final = 9999


def _parse_ts(raw: str | None, name: str) -> datetime | None:
    """ISO-8601 (`Z` or an offset; naive means UTC), `YYYY-MM-DD`, or digit-only unix epoch seconds (UTC)."""
    if raw is None:
        return None
    text = raw.strip()
    invalid = PayApiError(422, "invalid_request", f"{name} must be an ISO-8601 timestamp or unix epoch seconds")
    if text.isascii() and text.isdigit():
        if not _EPOCH_SECONDS_RE.fullmatch(text) or int(text) > _MAX_EPOCH_SECONDS:
            raise invalid
        return datetime.fromtimestamp(int(text), UTC)
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        value = (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).astimezone(UTC)
    except (OverflowError, ValueError):
        raise invalid from None
    if not _MIN_TS_YEAR <= value.year <= _MAX_TS_YEAR:
        raise invalid
    return value


def _filters(
    merchant: Merchant,
    status: OrderStatusFilter | None,
    order_id: str | None,
    from_ts: str | None,
    to_ts: str | None,
) -> list[ColumnElement[bool]]:
    where: list[ColumnElement[bool]] = [PayOrder.merchant_id == merchant.id]
    if status in ("pending", "settled"):
        where.append(PayOrder.status == status)
    elif status is not None:
        where.append(PayOrder.reconciliation_status == status)
    if order_id is not None:
        where.append(PayOrder.order_id == order_id)
    start = _parse_ts(from_ts, "from_ts")
    end = _parse_ts(to_ts, "to_ts")
    if start is not None:
        where.append(PayOrder.created_at >= start)
    if end is not None:
        where.append(PayOrder.created_at <= end)
    return where


def _export_filters(
    merchant: Merchant,
    status: OrderStatusFilter | None,
    order_id: str | None,
    from_ts: str | None,
    to_ts: str | None,
    from_: str | None,
    to: str | None,
    asset: str | None,
) -> list[ColumnElement[bool]]:
    """Export filters: the existing status / order_id / from_ts / to_ts plus Pay v2 `from`, `to` and `asset`.

    `from` / `to` accept an ISO date (YYYY-MM-DD, UTC) or an ISO timestamp. A date-only `to` includes that whole day.
    `asset` is ALL (default), KAS, USDC or USDT, case-insensitive.
    """
    where = _filters(merchant, status, order_id, from_ts, to_ts)
    if from_ is not None:
        where.append(PayOrder.created_at >= _parse_ts(from_, "from"))
    if to is not None:
        end = _parse_ts(to, "to")
        if end is not None and _DATE_ONLY_RE.fullmatch(to.strip()):
            try:
                end_exclusive = end + timedelta(days=1)
            except OverflowError:
                raise PayApiError(400, "invalid_request", "to is out of the supported date range") from None
            where.append(PayOrder.created_at < end_exclusive)
        elif end is not None:
            where.append(PayOrder.created_at <= end)
    if asset is not None:
        value = asset.strip().upper()
        if value not in EXPORT_ASSETS:
            raise PayApiError(422, "invalid_request", "asset must be ALL, KAS, USDC or USDT")
        if value != "ALL":
            where.append(PayOrder.settlement_asset == value)
    return where


async def _summary(db: AsyncSession, where: Sequence[ColumnElement[bool]]) -> dict[str, Any]:
    row = (
        await db.execute(
            select(
                func.count(PayOrder.id),
                func.coalesce(func.sum(PayOrder.amount_usd), 0),
                func.coalesce(func.sum(PayOrder.gross_sompi), 0),
                func.coalesce(func.sum(PayOrder.platform_fee_sompi), 0),
                func.coalesce(func.sum(PayOrder.platform_fee_usd), 0),
                func.coalesce(func.sum(PayOrder.net_settlement_sompi), 0),
                func.coalesce(func.sum(PayOrder.net_settlement_usd), 0),
                func.coalesce(func.sum(PayOrder.refund_count), 0),
                func.coalesce(func.sum(PayOrder.refunded_sompi), 0),
                func.coalesce(func.sum(PayOrder.refunded_usd), 0),
            ).where(and_(*where))
        )
    ).one()
    by_status = {
        str(name): int(count)
        for name, count in (
            await db.execute(
                select(PayOrder.reconciliation_status, func.count(PayOrder.id))
                .where(and_(*where))
                .group_by(PayOrder.reconciliation_status)
            )
        ).all()
    }
    return {
        "order_count": int(row[0]),
        "gross_usd": _usd(Decimal(row[1])),
        "gross_kas": kas_str(int(row[2])),
        "platform_fee_kas": kas_str(int(row[3])),
        "platform_fee_usd": _usd(Decimal(row[4])),
        "net_settlement_kas": kas_str(int(row[5])),
        "net_settlement_usd": _usd(Decimal(row[6])),
        "refund_count": int(row[7]),
        "refunded_kas": kas_str(int(row[8])),
        "refunded_usd": _usd(Decimal(row[9])),
        "by_reconciliation_status": by_status,
    }


async def _owned_order(db: AsyncSession, merchant: Merchant, session_id: str, *, lock: bool = False) -> PayOrder:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise _order_not_found()
    statement = select(PayOrder).where(PayOrder.session_id == session_id, PayOrder.merchant_id == merchant.id)
    if lock:
        statement = statement.with_for_update()
    order = (await db.execute(statement)).scalar_one_or_none()
    if order is None:
        raise _order_not_found()
    return order


async def _refunds_of(db: AsyncSession, order: PayOrder) -> list[PayRefund]:
    return list(
        (
            await db.execute(
                select(PayRefund)
                .where(PayRefund.pay_order_id == order.id)
                .order_by(PayRefund.created_at, PayRefund.refund_id)
            )
        )
        .scalars()
        .all()
    )


def _order_not_found() -> PayApiError:
    return PayApiError(404, "order_not_found", "no such KasGate Pay order for this merchant")


def _refund_not_found() -> PayApiError:
    return PayApiError(404, "refund_not_found", "no such refund for this order")


# ---------------------------------------------------------------- orders


@router.get("/orders", summary="List this merchant's KasGate Pay orders (testnet-10)")
async def list_orders(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    network: Annotated[str, Depends(get_pay_network)],
    status: Annotated[OrderStatusFilter | None, Query()] = None,
    order_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    from_ts: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    to_ts: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    limit: Annotated[int, Query(ge=1, le=LIST_LIMIT_MAX)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> JSONResponse:
    try:
        where = _filters(merchant, status, order_id, from_ts, to_ts)
    except PayApiError as exc:
        return exc.response()
    async with maker() as db:
        orders = (
            (
                await db.execute(
                    select(PayOrder)
                    .where(and_(*where))
                    .order_by(PayOrder.created_at.desc(), PayOrder.session_id)
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        summary = await _summary(db, where)
        settlements = await _settlements_of(db, [order.id for order in orders])
    return _json(
        {
            "orders": [order_payload(order, settlement=settlements.get(order.id), network=network) for order in orders],
            "total": summary["order_count"],
            "limit": limit,
            "offset": offset,
            "summary": summary,
        }
    )


_MERCHANT_REFUND_OPENAPI_DESCRIPTION = (
    "Each refund in refunds includes refund_kas_usd_rate (decimal string, USD per KAS with 8 decimals) "
    "and refund_usd_value (decimal string, USD with 2 decimals). KAS refunds are valued at the completion"
    " rate; USDC and USDT refunds use the refunded asset amount at one USD per token. Both are null while"
    " the refund is awaiting payout, when no rate was available at completion, and for earlier refunds "
    "without a stored completion rate."
)


@router.get(
    "/orders/{session_id}",
    summary="One KasGate Pay order with its refunds and itemized receipt",
    description=_MERCHANT_REFUND_OPENAPI_DESCRIPTION,
)
async def get_order(
    session_id: str,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    network: Annotated[str, Depends(get_pay_network)],
) -> JSONResponse:
    try:
        async with maker() as db:
            order = await _owned_order(db, merchant, session_id)
            refunds = await _refunds_of(db, order)
            settlements = await _settlements_of(db, [order.id])
    except PayApiError as exc:
        return exc.response()
    return _json(order_payload(order, refunds, settlements.get(order.id), network=network))


# ---------------------------------------------------------------- refunds


def _default_basis_amounts(
    basis: str, order: PayOrder, remaining_sompi: int, remaining_usd: Decimal
) -> tuple[int, Decimal]:
    """Suggested full refund of what is still refundable, on the merchant's default basis.

    "kas_amount" keeps the original KAS amount: the remaining KAS, valued in USD at the order's locked rate.
    "usd_value" keeps the original USD value: the remaining USD, converted to KAS at the order's locked rate.
    """
    rate = Decimal(order.kas_usd_rate)
    if basis == "kas_amount":
        sompi = remaining_sompi
        usd = min(usd_of_sompi(sompi, rate), remaining_usd) if sompi > 0 else Decimal("0")
    else:
        usd = remaining_usd
        sompi = min(sompi_of_usd(usd, rate), remaining_sompi) if usd > 0 else 0
    if sompi <= 0 or usd <= 0:
        raise PayApiError(422, "invalid_refund_amount", "the refund amount must be positive")
    return sompi, usd


def _requested_amounts(
    body: RefundCreateRequest,
    order: PayOrder,
    remaining_sompi: int,
    remaining_usd: Decimal,
    basis: str = "kas_amount",
) -> tuple[int, Decimal]:
    rate = Decimal(order.kas_usd_rate)
    if body.amount_kas is not None and body.amount_usd is not None:
        raise PayApiError(422, "invalid_request", "send amount_kas OR amount_usd, not both")
    if body.amount_kas is not None:
        sompi = int(Decimal(body.amount_kas) * SOMPI_PER_KAS)
        usd = min(usd_of_sompi(sompi, rate), remaining_usd)
    elif body.amount_usd is not None:
        usd = Decimal(body.amount_usd)
        sompi = min(sompi_of_usd(usd, rate), remaining_sompi) if usd > 0 else 0
    else:
        return _default_basis_amounts(basis, order, remaining_sompi, remaining_usd)
    if sompi <= 0 or (body.amount_usd is not None and usd <= 0):
        raise PayApiError(422, "invalid_refund_amount", "the refund amount must be positive")
    if sompi > remaining_sompi or usd > remaining_usd:
        raise PayApiError(
            422,
            "refund_exceeds_remaining",
            f"at most {kas_str(remaining_sompi)} KAS / {usd_str(remaining_usd)} USD of this order is still refundable",
        )
    return sompi, usd


def _refund_chain(body: RefundCreateRequest, order: PayOrder) -> str:
    if body.asset == "KAS":
        if body.chain not in (None, "kaspa"):
            raise PayApiError(422, "invalid_request", "KAS refunds are paid on kaspa")
        return "kaspa"
    if body.chain == "kaspa":
        raise PayApiError(422, "invalid_request", "stablecoin refunds are paid on an EVM chain (base or bnb)")
    if body.chain is not None:
        return body.chain
    if order.settlement_asset == body.asset and order.settlement_chain in ("base", "bnb"):
        return order.settlement_chain
    return STABLECOIN_DEFAULT_CHAIN[body.asset]


def _refund_recipient(
    validator: ValidateSettlementAddress, body: RefundCreateRequest, order: PayOrder, chain: str, network: str
) -> str:
    candidates = (
        [body.recipient_address]
        if body.recipient_address is not None
        else [order.customer_refund_address, order.payer_address]
    )
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            target = validator(body.asset, chain, candidate, network=network)
        except PAY_ADDRESSES.settlement_address_error as exc:
            if body.recipient_address is not None:
                message = getattr(exc, "message", "not a valid address")
                raise PayApiError(422, "invalid_recipient_address", f"recipient_address: {message}") from None
            continue
        address = getattr(target, "address", None)
        return address if isinstance(address, str) else candidate
    raise PayApiError(
        422,
        "recipient_address_required",
        "no valid refund address on file for this asset; send recipient_address "
        + (f"(a {kaspa_address_prefix(network)} address)" if body.asset == "KAS" else "(an EIP-55 EVM address)"),
    )


def _payout_uri(asset: str, chain: str, recipient: str, refund_sompi: int, refund_usd: Decimal, memo: str) -> str:
    if asset == "KAS":
        # The recipient already carries its network prefix (kaspa:... / kaspatest:...): never prefix it twice.
        return f"{recipient}?amount={kas_str(refund_sompi)}&message={memo}"
    return f"{asset.lower()}:{chain}:{recipient}?amount={usd_str(refund_usd)}&message={memo}"


_REFUND_IDEMPOTENCY_TTL_S: Final[int] = 86_400
_REFUND_IDEMPOTENCY_LOCK_TTL_S: Final[int] = 30
_REFUND_IDEMPOTENCY_WAIT_ATTEMPTS: Final[int] = 50
_REFUND_IDEMPOTENCY_WAIT_STEP_S: Final[float] = 0.1
_REFUND_IDEMPOTENCY_RESULT_PREFIX: Final[str] = "kasgate:idempotency:pay_refund_create:result:"
_REFUND_IDEMPOTENCY_LOCK_PREFIX: Final[str] = "kasgate:idempotency:pay_refund_create:lock:"


def _parse_refund_idempotency_key(request: Request) -> str | None:
    raw = request.headers.get("idempotency-key")
    if raw is None:
        return None
    key = raw.strip()
    if not key or not re.fullmatch(IDEMPOTENCY_KEY_RE, key):
        raise PayApiError(
            422,
            "invalid_idempotency_key",
            "Idempotency-Key must be 1 to 128 ASCII characters from [A-Za-z0-9._-]",
        )
    return key


def _refund_idempotency_hash(merchant_id: uuid.UUID, session_id: str, body: RefundCreateRequest) -> str:
    canonical = json.dumps(
        {
            "merchant_id": str(merchant_id),
            "session_id": session_id,
            "body": body.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _refund_idempotency_cached_response(raw: str | bytes, request_hash: str) -> JSONResponse:
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    record = json.loads(text)
    if record.get("request_hash") != request_hash:
        raise PayApiError(
            409,
            "idempotency_conflict",
            "Idempotency-Key was already used with a different refund request body",
        )
    return _json(record["body"], int(record.get("status_code", 201)))


@router.post(
    "/orders/{session_id}/refunds",
    status_code=201,
    summary="Create a non-custodial refund instruction for a settled order",
)
async def create_refund(
    session_id: str,
    request: Request,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    validator: Annotated[ValidateSettlementAddress, Depends(get_settlement_validator)],
    engine: Annotated[Any, Depends(get_pay_engine)],
) -> JSONResponse:
    lock_key: str | None = None
    lock_held = False
    try:
        idempotency_key = _parse_refund_idempotency_key(request)
        body = await _parse_body(request, RefundCreateRequest)
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _order_not_found()
        result_key: str | None = None
        request_hash: str | None = None
        if idempotency_key is not None:
            scope = f"{merchant.id}:{session_id}:{idempotency_key}"
            result_key = f"{_REFUND_IDEMPOTENCY_RESULT_PREFIX}{scope}"
            lock_key = f"{_REFUND_IDEMPOTENCY_LOCK_PREFIX}{scope}"
            request_hash = _refund_idempotency_hash(merchant.id, session_id, body)
            existing = await redis.get(result_key)
            if existing is not None:
                return _refund_idempotency_cached_response(existing, request_hash)
            acquired = await redis.set(lock_key, "1", nx=True, ex=_REFUND_IDEMPOTENCY_LOCK_TTL_S)
            if not acquired:
                for _ in range(_REFUND_IDEMPOTENCY_WAIT_ATTEMPTS):
                    await asyncio.sleep(_REFUND_IDEMPOTENCY_WAIT_STEP_S)
                    existing = await redis.get(result_key)
                    if existing is not None:
                        return _refund_idempotency_cached_response(existing, request_hash)
                raise PayApiError(
                    409,
                    "idempotency_in_progress",
                    "a refund request with this Idempotency-Key is already in progress",
                )
            lock_held = True
            existing = await redis.get(result_key)
            if existing is not None:
                return _refund_idempotency_cached_response(existing, request_hash)
        async with maker() as db:
            order = await _owned_order(db, merchant, session_id, lock=True)
            if order.status != "settled":
                raise PayApiError(409, "order_not_settled", "only settled orders can be refunded")
            chain = _refund_chain(body, order)
            recipient = _refund_recipient(validator, body, order, chain, network)
            committed = (
                await db.execute(
                    select(
                        func.coalesce(func.sum(PayRefund.refund_sompi), 0),
                        func.coalesce(func.sum(PayRefund.refund_usd), 0),
                    ).where(
                        PayRefund.pay_order_id == order.id,
                        PayRefund.status.in_((PAY_REFUND_AWAITING_PAYOUT, PAY_REFUND_COMPLETED)),
                    )
                )
            ).one()
            remaining_sompi = order.gross_sompi - int(committed[0])
            remaining_usd = Decimal(order.amount_usd) - Decimal(committed[1])
            refund_sompi, refund_usd = _requested_amounts(
                body, order, remaining_sompi, remaining_usd, merchant.refund_basis_default
            )
            created_at_daa = await _current_daa(engine) if body.asset == "KAS" else None
            if body.asset == "KAS" and not order.demo and created_at_daa is None:
                raise PayApiError(
                    503, "rpc_unavailable", "the node's DAA score is unavailable, so payout freshness can't be proven"
                )
            refund_id = "rfd_" + secrets.token_hex(16)
            memo = REFUND_MEMO_PREFIX + refund_id
            refund = PayRefund(
                id=uuid.uuid4(),
                refund_id=refund_id,
                pay_order_id=order.id,
                merchant_id=merchant.id,
                session_id=order.session_id,
                status=PAY_REFUND_AWAITING_PAYOUT,
                asset=body.asset,
                chain=chain,
                refund_sompi=refund_sompi,
                refund_usd=refund_usd,
                recipient_address=recipient,
                payout_uri=_payout_uri(body.asset, chain, recipient, refund_sompi, refund_usd, memo),
                memo=memo,
                reason=body.reason,
                created_at_daa=created_at_daa,
            )
            db.add(refund)
            await db.flush()
            await db.refresh(refund)
            payload = refund_payload(refund, order)
            await enqueue_event(
                db, merchant_id=merchant.id, event_type=EVENT_REFUND_CREATED, data=payload, source_id=refund_id
            )
            await db.commit()
        if result_key is not None and request_hash is not None:
            await redis.set(
                result_key,
                json.dumps({"request_hash": request_hash, "status_code": 201, "body": payload}),
                ex=_REFUND_IDEMPOTENCY_TTL_S,
            )
    except PayApiError as exc:
        return exc.response()
    finally:
        if lock_held and lock_key is not None:
            await redis.delete(lock_key)
    return _json(payload, 201)


@router.get(
    "/orders/{session_id}/refunds",
    summary="List the refunds of one KasGate Pay order",
    description=_MERCHANT_REFUND_OPENAPI_DESCRIPTION,
)
async def list_refunds(
    session_id: str,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        async with maker() as db:
            order = await _owned_order(db, merchant, session_id)
            refunds = await _refunds_of(db, order)
    except PayApiError as exc:
        return exc.response()
    return _json(
        {
            "session_id": order.session_id,
            "order_id": order.order_id,
            "refunds": [refund_payload(refund, order) for refund in refunds],
        }
    )


def refund_receipt_digest(fields: dict[str, Any]) -> bytes:
    return tagged_hash(REFUND_RECEIPT_TAG, canonical_json(fields).encode("utf-8"))


def sign_refund_receipt(secret: bytes, fields: dict[str, Any], aux: bytes) -> dict[str, Any]:
    """CPU-bound pure-Python BIP-340: run it with asyncio.to_thread."""
    signature = sign_schnorr(refund_receipt_digest(fields), secret, aux)
    return {**fields, "signature": signature.hex()}


def sandbox_refund_ref(refund_id: str) -> str:
    """The deterministic payout reference of a simulated TN10 refund (never a real tx hash)."""
    return hashlib.sha256(f"{REFUND_SANDBOX_TAG}\n{refund_id}".encode()).hexdigest()


def check_refund_verification(result: object, *, txid: str, refund: PayRefund) -> None:
    """Fail closed: verified, same txid/recipient, accepted, pays >= refund_sompi, and not older than the refund."""
    verified = getattr(result, "verified", None)
    if not isinstance(verified, bool):
        raise PayApiError(402, "l1_verification_failed", "unexpected verification result")
    if not verified:
        reason = getattr(result, "reason", None)
        raise _reason_failure(reason if isinstance(reason, str) and reason else "l1_verification_failed")
    for name in ("txid", "tx_id"):
        value = getattr(result, name, None)
        if value is not None and (not isinstance(value, str) or value.lower() != txid):
            raise PayApiError(402, "l1_txid_mismatch", "verification returned a different txid")
    expected = getattr(result, "expected_address", None)
    if expected is not None and expected != refund.recipient_address:
        raise PayApiError(402, "l1_payment_not_found", "verification checked a different address")
    accepted = getattr(result, "confirmations_or_accepted", None)
    if accepted is not None and (
        isinstance(accepted, bool) and not accepted or isinstance(accepted, int) and accepted < 1
    ):
        raise PayApiError(402, "l1_payment_not_found", "the payout is not accepted on L1 yet")
    paid = _int_field(result, "paid_sompi", "amount_sompi")
    if paid is None:
        raise PayApiError(402, "l1_verification_failed", "verification did not report the paid amount")
    if paid < refund.refund_sompi:
        raise PayApiError(402, "l1_underpaid", f"the payout must pay at least {refund.refund_sompi} sompi")
    block_daa = _int_field(result, "min_block_daa_score", "block_daa_score")
    if refund.created_at_daa is None:
        raise PayApiError(503, "rpc_unavailable", "the refund has no creation DAA score, so payout age is unknown")
    if block_daa is None:
        raise PayApiError(402, "l1_daa_score_missing", "verification did not report the payout's block DAA score")
    if block_daa < refund.created_at_daa:
        raise PayApiError(402, "l1_tx_predates_refund", "this transaction was accepted before the refund was created")


async def _verify_refund_payout(
    redis: Redis, claim: _TxidClaim, refund: PayRefund, verifier: VerifyPayL1Settlement, engine: Any, network: str
) -> None:
    try:
        async with asyncio.timeout(REFUND_VERIFY_TIMEOUT_SECONDS):
            outcome = verifier(
                claim.txid,
                expected_address=refund.recipient_address,
                min_amount_sompi=refund.refund_sompi,
                kaspa_engine=engine,
                expected_network=network,
            )
            result = await outcome if inspect.isawaitable(outcome) else outcome
        check_refund_verification(result, txid=claim.txid, refund=refund)
    except PayApiError:
        await _release_txid(redis, claim)
        raise
    except TimeoutError:
        await _release_txid(redis, claim)
        raise PayApiError(503, "rpc_unavailable", "L1 verification timed out; retry") from None
    except Exception:
        logger.exception("L1 verification of refund payout %s for %s failed", claim.txid, refund.refund_id)
        await _release_txid(redis, claim)
        raise PayApiError(503, "rpc_unavailable", "the payout could not be verified right now; retry") from None


_STABLECOIN_REFUND_RAILS: Final = {
    ("USDC", "base"): "base:usdc",
    ("USDT", "base"): "base:usdt",
    ("USDT", "bnb"): "bnb:usdt",
}
_STABLECOIN_REFUND_PENDING: Final = frozenset(
    {
        "tx_not_found",
        "insufficient_confirmations",
        "rpc_timeout",
        "rpc_unavailable",
        "rpc_error",
        "block_ahead_of_head",
        "malformed_reply",
        "malformed_status",
        "response_too_large",
        "destination_verifier_unconfigured",
    }
)


async def _verify_stablecoin_refund_payout(
    request: Request, redis: Redis, claim: _TxidClaim, refund: PayRefund
) -> None:
    """Read only proof that the merchant paid this stablecoin refund from their own wallet on Base or BNB.

    Uses the existing destination chain verifiers: the transaction must be confirmed and carry a transfer of the
    refund's token to the refund recipient worth at least the refund amount. Nothing is signed or moved.
    """
    from app.pay_routes import resolve_destination_verifier
    from app.settlement_verifier import SettlementVerificationError, decimal_to_atomic
    from app.swap.destination import RAIL_TOKEN_DECIMALS, DestinationOutcome
    from app.swap.types import StablecoinRail

    rail_name = _STABLECOIN_REFUND_RAILS.get((refund.asset, refund.chain))
    if rail_name is None:
        await _release_txid(redis, claim)
        raise PayApiError(422, "stablecoin_refund_unverifiable", "this refund chain cannot be verified")
    rail = StablecoinRail(rail_name)
    try:
        expected = decimal_to_atomic(Decimal(refund.refund_usd), decimals=RAIL_TOKEN_DECIMALS[rail], rounding="exact")
        verifier = resolve_destination_verifier(request.app.state)
        async with asyncio.timeout(REFUND_VERIFY_TIMEOUT_SECONDS):
            check = await verifier.check(
                rail=rail,
                provider="",
                tx_hash=claim.txid,
                recipient=refund.recipient_address,
                amount_usd=Decimal(refund.refund_usd),
            )
    except (TimeoutError, SettlementVerificationError):
        await _release_txid(redis, claim)
        raise PayApiError(503, "rpc_unavailable", "the payout could not be verified right now; retry") from None
    except Exception:
        logger.exception("stablecoin verification of refund payout %s failed", refund.refund_id)
        await _release_txid(redis, claim)
        raise PayApiError(503, "rpc_unavailable", "the payout could not be verified right now; retry") from None
    if check.outcome == DestinationOutcome.VERIFIED:
        proof = check.proof
        if proof is not None and proof.amount_atomic >= expected:
            return
        reason = "underpaid"
    else:
        reason = check.reason or "unverified"
    await _release_txid(redis, claim)
    if check.outcome == DestinationOutcome.PENDING or reason in _STABLECOIN_REFUND_PENDING:
        raise PayApiError(503, "rpc_unavailable", f"the payout is not confirmed yet ({reason}); retry")
    if reason == "underpaid":
        raise PayApiError(402, "refund_underpaid", "the payout pays the recipient less than the refund amount")
    if reason in ("no_matching_transfer", "wrong_token_contract", "wrong_rail"):
        raise PayApiError(
            402, "refund_token_mismatch", "the payout does not transfer the refund token to the recipient"
        )
    raise PayApiError(402, "refund_payout_not_found", f"the payout could not be verified ({reason})")


async def _tx_hash_used(maker: async_sessionmaker[AsyncSession], tx_hash: str, refund_id: str) -> bool:
    """The unique-constraint pre-check: another refund's payout, any order's payment, or a gateway ledger txid."""
    async with maker() as db:
        other_refund = (
            await db.execute(
                select(PayRefund.refund_id).where(PayRefund.tx_hash == tx_hash, PayRefund.refund_id != refund_id)
            )
        ).first()
        order_payment = (await db.execute(select(PayOrder.id).where(PayOrder.kas_tx_id == tx_hash).limit(1))).first()
        stablecoin_payout = (
            await db.execute(
                select(StablecoinSettlement.id)
                .where(
                    StablecoinSettlement.merchant_stablecoin_tx_hash.in_((tx_hash, tx_hash.removeprefix("0x")))
                    | (StablecoinSettlement.buyer_kas_txid == tx_hash)
                )
                .limit(1)
            )
        ).first()
    if other_refund is not None or order_payment is not None or stablecoin_payout is not None:
        return True
    return await txid_in_ledger(maker, tx_hash)


def _tx_hash_reused() -> PayApiError:
    return PayApiError(
        409,
        "tx_hash_already_used",
        "this transaction is already recorded for another payment or refund",
    )


async def _refund_receipt(
    order: PayOrder, refund: PayRefund, completed_at: datetime, network: str
) -> dict[str, Any] | None:
    secret = signing_secret(get_settings())
    if secret is None:
        return None
    if order.demo or refund.settlement_mode == SETTLEMENT_MODE_SANDBOX:
        secret = sandbox_signing_secret(secret)
    fields: dict[str, Any] = {
        "scheme": REFUND_RECEIPT_SCHEME,
        "network": network,
        "key_id": public_key_from_secret(secret).hex(),
        "refund_id": refund.refund_id,
        "session_id": order.session_id,
        "order_id": order.order_id,
        "invoice_id": order.invoice_id,
        "original_receipt_id": order.receipt_id,
        "asset": refund.asset,
        "chain": refund.chain,
        "refund_sompi": refund.refund_sompi,
        "refund_kas": kas_str(refund.refund_sompi),
        "refund_usd": _usd(refund.refund_usd),
        "recipient_address": refund.recipient_address,
        "memo": refund.memo,
        "tx_hash": refund.tx_hash,
        "settlement_mode": refund.settlement_mode,
        "completed_at_utc": _iso(completed_at),
    }
    return await asyncio.to_thread(sign_refund_receipt, secret, fields, secrets.token_bytes(32))


async def _load_refund(db: AsyncSession, order: PayOrder, refund_id: str, *, lock: bool = False) -> PayRefund:
    if not _REFUND_ID_RE.fullmatch(refund_id):
        raise _refund_not_found()
    statement = select(PayRefund).where(PayRefund.refund_id == refund_id, PayRefund.pay_order_id == order.id)
    if lock:
        statement = statement.with_for_update()
    refund = (await db.execute(statement)).scalar_one_or_none()
    if refund is None:
        raise _refund_not_found()
    return refund


def _already_completed() -> PayApiError:
    return PayApiError(409, "refund_already_completed", "this refund is already completed")


@router.post(
    "/orders/{session_id}/refunds/{refund_id}/confirm",
    summary="Record the merchant's refund payout",
    description=(
        "The merchant pays every refund from their own wallet. The gateway only records and "
        "verifies the payout; it never holds or moves funds. KAS: tx_hash must be an accepted "
        "transaction paying the recipient at least refund_sompi, accepted after the refund was "
        "created. On Mainnet, USDC and USDT refunds are confirmed by read only checks of tx_hash "
        "(0x followed by 64 hexadecimal characters): a confirmed transfer of the refund token to "
        "the refund recipient for at least the refund amount. Supported rails are USDC on Base, "
        "USDT on Base and USDT on BNB. On TN10, stablecoin refunds remain sandbox only and use "
        "sandbox_simulate=true. sandbox_simulate is only for demo orders and TN10 stablecoin "
        "refunds (settlement_mode tn10_sandbox), and simulated refunds are refused on Mainnet. The "
        "tx_hash is unique across refunds, cannot be an order payment or ledger txid, and is locked"
        " in Redis before it is verified. Mints a signed refund_receipt and emits "
        "pay.refund_completed."
    ),
)
async def confirm_refund(
    session_id: str,
    refund_id: str,
    request: Request,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    redis: Annotated[Redis, Depends(get_redis)],
    verifier: Annotated[VerifyPayL1Settlement, Depends(get_l1_verifier)],
    engine: Annotated[Any, Depends(get_pay_engine)],
    network: Annotated[str, Depends(get_pay_network)],
) -> JSONResponse:
    lock_key = REFUND_LOCK_PREFIX + refund_id
    locked = False
    try:
        body = await _parse_body(request, RefundConfirmRequest)
        async with maker() as db:
            order = await _owned_order(db, merchant, session_id)
            refund = await _load_refund(db, order, refund_id)
        if refund.status == PAY_REFUND_COMPLETED:
            raise _already_completed()
        if body.sandbox_simulate:
            _require_testnet(network)  # a simulated payout may never be recorded outside testnet-10
        sandbox_allowed = order.demo or refund.asset != "KAS"
        if body.sandbox_simulate and body.tx_hash is not None:
            raise PayApiError(422, "invalid_request", "send tx_hash OR sandbox_simulate, not both")
        if body.sandbox_simulate and not sandbox_allowed:
            raise PayApiError(
                422,
                "sandbox_not_allowed",
                "real KAS refunds must be proven with the payout tx_hash; "
                "sandbox is only for demo or TN10 stablecoin refunds",
            )
        stablecoin_payout = False
        if not body.sandbox_simulate:
            if body.tx_hash is None:
                raise PayApiError(422, "invalid_request", "tx_hash is required (or sandbox_simulate where allowed)")
            if refund.asset != "KAS":
                if network != "kaspa:mainnet":
                    raise PayApiError(
                        422,
                        "stablecoin_refund_unverifiable",
                        "TN10 stablecoin refunds can only be simulated: send sandbox_simulate=true",
                    )
                if not _EVM_TX_HASH_RE.fullmatch(body.tx_hash):
                    raise PayApiError(422, "invalid_request", "tx_hash must be a 0x prefixed 64 hex transaction hash")
                stablecoin_payout = True
            elif not _KAS_TXID_RE.fullmatch(body.tx_hash):
                raise PayApiError(422, "invalid_request", "tx_hash must be a 64-hex Kaspa transaction id")
        if not await redis.set(lock_key, "1", nx=True, ex=REFUND_LOCK_TTL_SECONDS):
            raise PayApiError(409, "refund_busy", "this refund is being confirmed by another request; retry")
        locked = True
        claim: _TxidClaim | None = None
        if body.sandbox_simulate:
            tx_hash = sandbox_refund_ref(refund.refund_id)
            mode = SETTLEMENT_MODE_SANDBOX
        else:
            tx_hash = (body.tx_hash or "").lower()
            mode = SETTLEMENT_MODE_L1
            # Replay guard BEFORE verification: the unique index pre-check, then the Redis txid locks.
            if await _tx_hash_used(maker, tx_hash, refund.refund_id):
                raise _tx_hash_reused()
            claim = _TxidClaim(txid=tx_hash, session_id=refund.refund_id)
            try:
                await _claim_txid(redis, claim)
            except PayApiError:
                raise _tx_hash_reused() from None
            if stablecoin_payout:
                await _verify_stablecoin_refund_payout(request, redis, claim, refund)
            else:
                await _verify_refund_payout(redis, claim, refund, verifier, engine, network)
        completion_rate = await _refund_completion_rate(request, refund.refund_id)
        completed_at = datetime.now(UTC)
        try:
            async with maker() as db:
                order = await _owned_order(db, merchant, session_id, lock=True)
                refund = await _load_refund(db, order, refund_id, lock=True)
                if refund.status == PAY_REFUND_COMPLETED:
                    raise _already_completed()
                refund.tx_hash = tx_hash
                refund.settlement_mode = mode
                refund.refund_receipt = await _refund_receipt(order, refund, completed_at, network)
                refund.status = PAY_REFUND_COMPLETED
                refund.completed_at = completed_at
                refund.refund_kas_usd_rate = completion_rate
                refund.kas_filing_rate_at_refund = await _filing_rate_at_refund(request, redis, order, completion_rate)
                order.refund_count += 1
                order.refunded_sompi += refund.refund_sompi
                order.refunded_usd = Decimal(order.refunded_usd) + Decimal(refund.refund_usd)
                await db.flush()
                payload = refund_payload(refund, order)
                await enqueue_event(
                    db,
                    merchant_id=merchant.id,
                    event_type=EVENT_REFUND_COMPLETED,
                    data=payload,
                    source_id=refund.refund_id,
                )
                await db.commit()
        except IntegrityError:
            if claim is not None:
                await _release_txid(redis, claim)
            raise _tx_hash_reused() from None
        except PayApiError:
            if claim is not None:
                await _release_txid(redis, claim)
            raise
        except SQLAlchemyError:
            logger.exception("could not record refund %s", refund_id)
            if claim is not None:
                await _release_txid(redis, claim)
            raise PayApiError(503, "service_unavailable", "the refund could not be recorded; retry") from None
        if claim is not None:
            await _persist_txid(redis, claim)
    except PayApiError as exc:
        return exc.response()
    finally:
        if locked:
            await redis.delete(lock_key)
    return _json(payload)


# ---------------------------------------------------------------- exports


def csv_safe(value: object) -> str:
    """Neutralise spreadsheet formula injection: prefix ' when the text (or its first non-blank char) is a trigger."""
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_TRIGGERS) or text.lstrip(" \t\r\n").startswith(_FORMULA_TRIGGERS):
        return "'" + text
    return text


async def _export_rows(
    maker: async_sessionmaker[AsyncSession], where: Sequence[ColumnElement[bool]], *, with_summary: bool = True
) -> tuple[
    list[PayOrder], dict[uuid.UUID, list[PayRefund]], dict[uuid.UUID, StablecoinSettlement], dict[str, Any], bool
]:
    """The rows (at most EXPORT_ROW_LIMIT), their refunds, their stablecoin settlements (left join: absent for
    KAS-native orders), the summary, and whether more rows matched (truncated)."""
    limit = EXPORT_ROW_LIMIT
    async with maker() as db:
        # One extra row tells a truncated export from one that has exactly `limit` rows.
        fetched = list(
            (
                await db.execute(
                    select(PayOrder)
                    .where(and_(*where))
                    .order_by(PayOrder.created_at, PayOrder.session_id)
                    .limit(limit + 1)
                )
            )
            .scalars()
            .all()
        )
        truncated = len(fetched) > limit
        orders = fetched[:limit]
        refunds: dict[uuid.UUID, list[PayRefund]] = {order.id: [] for order in orders}
        if orders:
            rows = (
                await db.execute(
                    select(PayRefund)
                    .where(PayRefund.pay_order_id.in_(list(refunds)))
                    .order_by(PayRefund.created_at, PayRefund.refund_id)
                )
            ).scalars()
            for refund in rows:
                refunds[refund.pay_order_id].append(refund)
        settlements = await _settlements_of(db, [order.id for order in orders])
        summary = await _summary(db, where) if with_summary else {}
    return orders, refunds, settlements, summary, truncated


def _stable_amount(value: Decimal) -> str:
    return format(Decimal(value).quantize(Decimal("0.000001")), "f")


def bookkeeping_fields(order: PayOrder, settlement: StablecoinSettlement | None) -> dict[str, Any]:
    """Pay v2 tax & bookkeeping fields of one order, exact to the unit (CSV column order follows this dict).

    KAS orders: settled_amount is the net KAS settlement (8 decimals) and kaspa_tx_hash the L1 txid; there is no
    destination-chain payout hash. Stablecoin orders: settled_amount is the merchant's exact stablecoin payout
    (6 decimals) once the settlement is FINISHED, kaspa_tx_hash the buyer's Kaspa txid, and settlement_tx_hash the
    payout hash verified on its destination chain. Unsettled orders have no settled_amount / confirmed_at.
    """
    settled = order.status == "settled" or order.reconciliation_status == "stablecoin_settled"
    if settlement is not None:
        finished = settlement.status == "finished"
        asset = order.settlement_asset
        settled_amount = _stable_amount(settlement.merchant_payout_usd) if finished else None
        kaspa_tx = settlement.buyer_kas_txid
        payout_hash = verified_payout_hash(settlement)
        confirmed_at = settlement.settled_at if finished else None
        rate = settlement.oracle_kas_usd
    else:
        asset = order.settlement_asset
        settled_amount = kas_str(order.net_settlement_sompi) if settled else None
        kaspa_tx = order.kas_tx_id
        payout_hash = None
        confirmed_at = order.settled_at if settled else None
        rate = order.kas_usd_rate
    return {
        "created_at": _iso(order.created_at),
        "confirmed_at": _iso(confirmed_at),
        "fiat_amount": _usd(order.amount_usd),
        "fiat_currency": "USD",
        "settlement_asset": asset,
        "settled_amount": settled_amount,
        "exchange_rate_snapshot": format(Decimal(rate), "f"),
        "kaspa_tx_hash": kaspa_tx,
        "settlement_tx_hash": payout_hash,
    }


def _csv_kas(sompi: int) -> str:
    """Exact KAS with all 8 decimals, from integer sompi."""
    whole, fraction = divmod(abs(sompi), SOMPI_PER_KAS)
    sign = "-" if sompi < 0 else ""
    return f"{sign}{whole}.{fraction:08d}"


def _csv_refund_asset_amount(refund: PayRefund) -> str:
    """Exact refund amount in the refunded asset: KAS 8 decimals, USDC and USDT 6 decimals."""
    if refund.asset == "KAS":
        return _csv_kas(refund.refund_sompi)
    if refund.asset not in ("USDC", "USDT"):
        raise ValueError("unsupported refund asset")
    # Convert the stored decimal to integer base units without floating point or context rounding.
    numerator, denominator = Decimal(refund.refund_usd).as_integer_ratio()
    units, remainder = divmod(abs(numerator) * 1_000_000, denominator)
    if remainder:
        raise ValueError("refund amount has more than 6 decimal places")
    whole, fraction = divmod(units, 1_000_000)
    sign = "-" if numerator < 0 else ""
    return f"{sign}{whole}.{fraction:06d}"


def csv_row(order: PayOrder, refunds: Sequence[PayRefund], settlement: StablecoinSettlement | None = None) -> list[str]:
    hashes = ";".join(r.tx_hash for r in refunds if r.status == PAY_REFUND_COMPLETED and r.tx_hash)
    three = three_hash_fields(order, settlement)
    bookkeeping = bookkeeping_fields(order, settlement)
    # CSV carries the price as quoted to the buyer; gross_fiat_usd keeps the USD value.
    if order.price_currency and order.fiat_amount is not None:
        from app.fiat_fx import fiat_str

        bookkeeping["fiat_amount"] = fiat_str(order.fiat_amount, order.price_currency)
        bookkeeping["fiat_currency"] = order.price_currency
    filing = order_filing_fields(order)
    if settlement is None and bookkeeping["settled_amount"] is not None:
        bookkeeping["settled_amount"] = _csv_kas(order.net_settlement_sompi)
    values: list[object] = [
        _iso(order.created_at),
        order.session_id,
        order.order_id,
        order.invoice_id,
        order.reconciliation_status,
        order.rail,
        _usd(order.amount_usd),
        _csv_kas(order.gross_sompi),
        format(Decimal(order.kas_usd_rate), "f"),
        _csv_kas(order.platform_fee_sompi),
        _usd(order.platform_fee_usd),
        _csv_kas(order.net_settlement_sompi),
        _usd(order.net_settlement_usd),
        order.kas_tx_id,
        order.settlement_tx_hash,
        order.receipt_id,
        order.refund_count,
        _csv_kas(order.refunded_sompi),
        _usd(order.refunded_usd),
        hashes,
        "true" if order.demo else "false",
        "true" if order.merchant_authenticated else "false",
        order.settlement_mode,
        three["rail"],
        three["provider"],
        three["buyer_kas_txid"],
        three["swap_tx_hash"],
        three["merchant_stablecoin_tx_hash"],
        *bookkeeping.values(),
        "order",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        filing["filing_currency"],
        filing["kas_filing_rate_at_sale"],
        None,
    ]
    return [csv_safe(value) for value in values]


def csv_refund_row(order: PayOrder, refund: PayRefund) -> list[str]:
    """One completed refund, linked to its order. Original sale amounts are left empty so they are not repeated."""
    completed = _iso(refund.completed_at)
    values: dict[str, object] = {
        "timestamp_utc": completed,
        "session_id": order.session_id,
        "order_id": order.order_id,
        "invoice_id": order.invoice_id,
        "receipt_id": order.receipt_id,
        "refund_tx_hashes": refund.tx_hash,
        "demo": "true" if order.demo else "false",
        "merchant_authenticated": "true" if order.merchant_authenticated else "false",
        "settlement_mode": refund.settlement_mode,
        "created_at": _iso(refund.created_at),
        "confirmed_at": completed,
        "settlement_asset": refund.asset,
        "exchange_rate_snapshot": format(Decimal(order.kas_usd_rate), "f"),
        "kaspa_tx_hash": refund.tx_hash if refund.asset == "KAS" else None,
        "row_type": "refund",
        "refund_id": refund.refund_id,
        "refund_txid": refund.tx_hash,
        "refund_kas": _csv_kas(refund.refund_sompi),
        "refund_date_utc": completed,
        "refund_asset": refund.asset,
        "refund_asset_amount": _csv_refund_asset_amount(refund),
        **refund_day_fields(refund),
        **refund_filing_fields(refund, order),
    }
    return [csv_safe(values.get(column)) for column in CSV_COLUMNS]


@router.get("/export.csv", summary="Export this merchant's KasGate Pay orders as CSV (RFC 4180)")
async def export_csv(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    status: Annotated[OrderStatusFilter | None, Query()] = None,
    order_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    from_ts: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    to_ts: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    from_: Annotated[str | None, Query(alias="from", min_length=1, max_length=40)] = None,
    to: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    asset: Annotated[str | None, Query(min_length=1, max_length=8)] = None,
) -> Response:
    try:
        where = _export_filters(merchant, status, order_id, from_ts, to_ts, from_, to, asset)
    except PayApiError as exc:
        return exc.response()
    orders, refunds, settlements, _, truncated = await _export_rows(maker, where, with_summary=False)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CSV_COLUMNS)
    for order in orders:
        order_refunds = refunds[order.id]
        writer.writerow(csv_row(order, order_refunds, settlements.get(order.id)))
        # Pending refunds have not moved funds yet; only completed refunds are bookkeeping entries.
        for refund in order_refunds:
            if refund.status == PAY_REFUND_COMPLETED:
                writer.writerow(csv_refund_row(order, refund))
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            **NO_STORE,
            "Content-Disposition": 'attachment; filename="kasgate-pay-orders.csv"',
            "X-KasGate-Export-Truncated": "true" if truncated else "false",
        },
    )


@router.get("/export.json", summary="Export this merchant's KasGate Pay orders as JSON")
async def export_json(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    network: Annotated[str, Depends(get_pay_network)],
    status: Annotated[OrderStatusFilter | None, Query()] = None,
    order_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    from_ts: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    to_ts: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    from_: Annotated[str | None, Query(alias="from", min_length=1, max_length=40)] = None,
    to: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    asset: Annotated[str | None, Query(min_length=1, max_length=8)] = None,
) -> JSONResponse:
    try:
        where = _export_filters(merchant, status, order_id, from_ts, to_ts, from_, to, asset)
    except PayApiError as exc:
        return exc.response()
    orders, refunds, settlements, summary, truncated = await _export_rows(maker, where)
    return _json(
        {
            "exported_at_utc": _iso(datetime.now(UTC)),
            "network": network,
            "truncated": truncated,
            "limit": EXPORT_ROW_LIMIT,
            "summary": summary,
            "orders": [
                order_payload(order, refunds[order.id], settlements.get(order.id), network=network) for order in orders
            ],
        }
    )
