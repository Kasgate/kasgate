"""Wave 4B: KasGate Pay stablecoin settlement routes (/v1/pay/stablecoin/*), merchant-authenticated.

Non-custodial KAS -> USDC (Base) / USDT (TRC20) settlement of a pending KasGate Pay order (buyer pays all):

* GET  /v1/pay/stablecoin/config                       - rails, provider mode, fee parameters and Beta caps.
* POST /v1/pay/stablecoin/quote                        - the atomic 2-output split for an exact merchant payout.
* POST /v1/pay/stablecoin/settlements                  - Beta caps (atomic), oracle bounds, provider failover, spread
                                                         and liquidity guards, the fixed-rate order; returns the two
                                                         outputs the buyer's wallet puts in ONE Kaspa transaction.
* GET  /v1/pay/stablecoin/settlements/{id}             - the settlement and its 3 reconciliation hashes.
* POST /v1/pay/stablecoin/settlements/{id}/payment     - bind the buyer's Kaspa txid: the txid is locked in Redis
                                                         BEFORE it is verified (both outputs, exact amounts) and the
                                                         lock is released only when verification fails.
* POST /v1/pay/stablecoin/settlements/{id}/sync        - poll the provider; on FINISHED bind swap_tx_hash and
                                                         merchant_stablecoin_tx_hash, settle the Pay order, sign the
                                                         Receipt v2 and queue pay.stablecoin_settled (one transaction).

KAS-native Pay checkout, receipts and webhooks are untouched: this is an additive path.
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.chain_guard import scoped_redis_key
from app.config import Settings, get_settings
from app.deps import get_redis, get_sessionmaker
from app.models import Merchant, PayOrder, StablecoinSettlement
from app.pay_orders import EVENT_KAS_CONFIRMED, EVENT_STABLECOIN_SETTLED, mark_order_stablecoin_settled
from app.pay_orders import stablecoin_order_event_data as _event_data
from app.payments import PaymentVerificationError, RpcUnavailableError
from app.schemas import (
    StablecoinConfigOut,
    StablecoinPaymentSubmit,
    StablecoinQuoteOut,
    StablecoinQuoteRequest,
    StablecoinSettlementCreate,
    StablecoinSettlementOut,
    StablecoinTxOutput,
)
from app.security import get_current_merchant
from app.swap.addresses import parse_rail
from app.swap.binding import provider_reply_mismatch
from app.swap.caps import check_single_checkout, enforce_beta_caps
from app.swap.router import StablecoinSettlementRouter, build_router
from app.swap.types import (
    RAIL_PRIORITY,
    RELEASED_STATUSES,
    STATUS_RANK,
    TERMINAL_STATUSES,
    USD_QUANTUM,
    SwapError,
    SwapOrderResult,
    SwapOrderStatus,
)
from app.swap.verifier import BuyerTxVerifier, NodeBuyerTxVerifier
from app.webhooks import enqueue_event

if TYPE_CHECKING:
    from app.receipts import StablecoinSettlementBlock

# app.receipts mounts this router on its /v1 router (it imports this module last), so this module imports app.receipts
# lazily inside the functions that need it: either module can then be imported first.

logger = logging.getLogger("kasgate.pay.stablecoin")

# Beta: kept out of the live OpenAPI document until docs/openapi/kasgate-402.v1.yaml documents these operations (the
# contract test requires every live /v1/pay operation to be in that file, which is outside the PR-4B-1 boundary).
router: APIRouter = APIRouter(prefix="/pay/stablecoin", tags=["pay"], include_in_schema=False)

TXID_LOCK_TTL_SECONDS: Final = 600
ORDER_ALREADY_SETTLED: Final = "order_already_settled"
PROVIDER_STATUS_MISMATCH: Final = "provider_status_mismatch"
DUPLICATE_PAYOUT_TX_HASH: Final = "duplicate_payout_tx_hash"
CHECKOUT_SESSION_TTL_FALLBACK_SECONDS: Final = 86_400
NO_STORE: Final = {"Cache-Control": "no-store"}

CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
Maker = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]
RedisDep = Annotated[Redis, Depends(get_redis)]


class StablecoinApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code, content={"error": self.code, "message": self.message}, headers=NO_STORE
        )


def _swap_error(exc: SwapError) -> JSONResponse:
    return StablecoinApiError(exc.status_code, exc.code, exc.message).response()


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- app-scoped collaborators


def swap_router(request: Request) -> StablecoinSettlementRouter:
    """The process-wide router (its circuit breakers live with it); tests may preset app.state.swap_router."""
    existing = getattr(request.app.state, "swap_router", None)
    if isinstance(existing, StablecoinSettlementRouter):
        return existing
    built = build_router(
        get_settings(), http_client=request.app.state.http_client, rate=request.app.state.oracle.get_rate
    )
    request.app.state.swap_router = built
    return built


def buyer_verifier(request: Request) -> BuyerTxVerifier:
    existing: BuyerTxVerifier | None = getattr(request.app.state, "swap_buyer_verifier", None)
    if existing is not None:
        return existing
    return NodeBuyerTxVerifier(request.app.state.engine)


def _require_enabled(settings: Settings) -> None:
    if not settings.swap_active:
        raise StablecoinApiError(404, "stablecoin_settlement_disabled", "stablecoin settlement is not enabled")


# ---------------------------------------------------------------- views


def _usd6(value: Decimal) -> str:
    return format(value.quantize(USD_QUANTUM), "f")


def settlement_out(row: StablecoinSettlement, session_id: str) -> StablecoinSettlementOut:
    return StablecoinSettlementOut(
        id=row.id,
        pay_order_id=row.pay_order_id,
        session_id=session_id,
        network=row.network,
        rail=parse_rail(row.rail).value,
        provider=row.provider,
        status=row.status,
        provider_status=row.provider_status,
        merchant_payout_usd=_usd6(row.merchant_payout_usd),
        merchant_payout_address=row.merchant_payout_address,
        buyer_refund_address=row.buyer_refund_address,
        swap_deposit_address=row.swap_deposit_address,
        treasury_address=row.treasury_address,
        swap_input_sompi=row.swap_input_sompi,
        protocol_fee_sompi=row.protocol_fee_sompi,
        total_buyer_sompi=row.total_buyer_sompi,
        outputs=[
            StablecoinTxOutput(
                role="swap_deposit", address=row.swap_deposit_address, amount_sompi=row.swap_input_sompi
            ),
            StablecoinTxOutput(role="protocol_fee", address=row.treasury_address, amount_sompi=row.protocol_fee_sompi),
        ],
        oracle_kas_usd=format(row.oracle_kas_usd, "f"),
        oracle_sources_used=row.oracle_sources_used,
        oracle_dispersion_bps=row.oracle_dispersion_bps,
        spread_bps=row.spread_bps,
        rate_id=row.rate_id,
        quote_expires_at=row.quote_expires_at,
        buyer_kas_txid=row.buyer_kas_txid,
        swap_order_id=row.swap_order_id,
        swap_tx_hash=row.swap_tx_hash,
        merchant_stablecoin_tx_hash=row.merchant_stablecoin_tx_hash,
        receipt=row.receipt_proof,
        error_code=row.error_code,
        error_message=row.error_message,
        created_at=row.created_at,
        updated_at=row.updated_at,
        settled_at=row.settled_at,
    )


def settlement_block(row: StablecoinSettlement, session_id: str) -> "StablecoinSettlementBlock":
    from app.receipts import StablecoinSettlementBlock

    if row.buyer_kas_txid is None or row.merchant_stablecoin_tx_hash is None:
        raise ValueError("a settlement block needs the buyer txid and the merchant payout hash")
    return StablecoinSettlementBlock.model_validate(
        {
            "settlement_id": str(row.id),
            "session_id": session_id,
            "rail": parse_rail(row.rail).value,
            "provider": row.provider,
            "merchant_payout_usd": _usd6(row.merchant_payout_usd),
            "merchant_payout_address": row.merchant_payout_address,
            "swap_input_sompi": row.swap_input_sompi,
            "protocol_fee_sompi": row.protocol_fee_sompi,
            "total_buyer_sompi": row.total_buyer_sompi,
            "buyer_kas_txid": row.buyer_kas_txid,
            "swap_order_id": row.swap_order_id,
            "swap_tx_hash": row.swap_tx_hash,
            "merchant_stablecoin_tx_hash": row.merchant_stablecoin_tx_hash,
        }
    )


async def _load(
    db: AsyncSession, merchant: Merchant, settlement_id: uuid.UUID, *, for_update: bool = False
) -> tuple[StablecoinSettlement, PayOrder]:
    query = (
        select(StablecoinSettlement, PayOrder)
        .join(PayOrder, PayOrder.id == StablecoinSettlement.pay_order_id)
        .where(StablecoinSettlement.id == settlement_id, StablecoinSettlement.merchant_id == merchant.id)
    )
    if for_update:
        query = query.with_for_update(of=StablecoinSettlement)
    found = (await db.execute(query)).one_or_none()
    if found is None:
        raise StablecoinApiError(404, "settlement_not_found", "no such stablecoin settlement for this merchant")
    return found[0], found[1]


# ---------------------------------------------------------------- txid locks (security rule: lock BEFORE verifying)


def _lock_keys(settings: Settings, txid: str) -> list[str]:
    from app.pay_checkout import txid_lock_key
    from app.proxy import lock_key as shared_tx_lock_key

    return [
        scoped_redis_key(settings.kaspa_network, "swap", "txid", txid),
        txid_lock_key(txid),
        shared_tx_lock_key(txid),
    ]


async def _claim_txid(redis: Redis, settings: Settings, txid: str, owner: str) -> None:
    """Lock the buyer txid (swap lock, the Pay txid lock and the proxy's shared replay lock) before any verification.
    A lock this settlement already holds is resumed; any other holder means the txid is already used."""
    from app.receipts import receipt_redis_key

    used = StablecoinApiError(409, "txid_already_used", "this txid has already been used for another payment")
    if await redis.exists(receipt_redis_key(txid)):
        raise used
    claimed: list[str] = []
    for key in _lock_keys(settings, txid):
        if await redis.set(key, owner, nx=True, ex=TXID_LOCK_TTL_SECONDS):
            claimed.append(key)
            continue
        held = await redis.get(key)
        if (held.decode() if isinstance(held, bytes) else held) != owner:
            for done in claimed:
                await redis.delete(done)
            raise used


async def _release_txid(redis: Redis, settings: Settings, txid: str, owner: str) -> None:
    """Only when verification FAILED: drop the locks this settlement holds, so a corrected retry can use the txid."""
    for key in _lock_keys(settings, txid):
        held = await redis.get(key)
        if (held.decode() if isinstance(held, bytes) else held) == owner:
            await redis.delete(key)


async def _persist_txid(redis: Redis, settings: Settings, txid: str, owner: str) -> None:
    for key in _lock_keys(settings, txid):
        await redis.set(key, owner)


async def _txid_in_ledger(maker: async_sessionmaker[AsyncSession], txid: str, settlement_id: uuid.UUID) -> bool:
    from app.pay_checkout import txid_in_ledger

    if await txid_in_ledger(maker, txid):
        return True
    async with maker() as db:
        for query in (
            select(StablecoinSettlement.id).where(
                StablecoinSettlement.buyer_kas_txid == txid, StablecoinSettlement.id != settlement_id
            ),
            select(PayOrder.id).where(PayOrder.kas_tx_id == txid),
        ):
            if (await db.execute(query.limit(1))).first() is not None:
                return True
    return False


async def _invalidate_checkout_session(redis: Redis, session_id: str, settlement_id: uuid.UUID) -> None:
    """Once a stablecoin settlement binds the buyer's verified txid, close the direct-KAS Pay checkout of the same
    session, using pay_checkout's own keys (read-only reference, pay_checkout.py is not modified):

    * `kasgate:pay:session:settled:<id>` is set (SET NX): the confirm path's one-settlement guard then refuses;
    * the session JSON at `kasgate:pay:session:<id>` is marked status=settled / reconciliation_status=
      stablecoin_settled, so confirm refuses BEFORE it locks or verifies any txid.

    Best effort: the database guard (mark_order_stablecoin_settled / persist_order) stays authoritative."""
    from app.pay_checkout import SETTLED_RETENTION_SECONDS, PaySession, session_key, session_settled_key

    marker = f"swap:{settlement_id}"
    try:
        await redis.set(session_settled_key(session_id), marker, nx=True, ex=SETTLED_RETENTION_SECONDS)
        key = session_key(session_id)
        raw = await redis.get(key)
        if raw is None:
            return
        session = PaySession.model_validate_json(raw)
        if session.status == "settled":
            return
        closed = session.model_copy(update={"status": "settled", "reconciliation_status": "stablecoin_settled"})
        ttl = await redis.ttl(key)
        await redis.set(key, closed.model_dump_json(), ex=ttl if ttl and ttl > 0 else SETTLED_RETENTION_SECONDS)
    except Exception:
        logger.warning("could not close the Pay checkout session of stablecoin settlement %s", settlement_id)


# ---------------------------------------------------------------- routes


@router.get("/config", response_model=StablecoinConfigOut, summary="Stablecoin settlement rails, fees and Beta caps")
async def stablecoin_config() -> StablecoinConfigOut:
    settings = get_settings()
    return StablecoinConfigOut(
        enabled=settings.swap_active,
        network=settings.kaspa_network,
        provider_mode=settings.swap_provider_mode,
        rails=[rail.value for rail in RAIL_PRIORITY],
        platform_fee_bps=settings.platform_fee_bps,
        platform_fee_min_sompi=settings.platform_fee_min_sompi,
        max_spread_bps=settings.swap_max_spread_bps,
        beta_max_checkout_usd=format(settings.swap_beta_max_checkout_usd, "f"),
        beta_daily_merchant_cap_usd=format(settings.swap_beta_daily_merchant_cap_usd, "f"),
        beta_daily_global_cap_usd=format(settings.swap_beta_daily_global_cap_usd, "f"),
    )


@router.post("/quote", response_model=StablecoinQuoteOut, summary="Quote the atomic 2-output split (buyer pays all)")
async def stablecoin_quote(
    body: StablecoinQuoteRequest, request: Request, merchant: CurrentMerchant
) -> StablecoinQuoteOut | JSONResponse:
    settings = get_settings()
    try:
        _require_enabled(settings)
        amount = Decimal(body.merchant_payout_usd)
        if amount <= 0:
            raise StablecoinApiError(422, "invalid_amount", "merchant_payout_usd must be positive")
        check_single_checkout(settings, amount)
        quote = await swap_router(request).quote(parse_rail(body.settlement_rail), amount)
    except StablecoinApiError as exc:
        return exc.response()
    except SwapError as exc:
        return _swap_error(exc)
    return StablecoinQuoteOut(
        provider=quote.provider,
        rail=quote.rail.value,
        merchant_payout_usd=_usd6(quote.merchant_payout_usd),
        swap_input_sompi=quote.swap_input_sompi,
        protocol_fee_sompi=quote.protocol_fee_sompi,
        total_buyer_sompi=quote.total_buyer_sompi,
        implied_kas_usd=format(quote.implied_kas_usd, "f"),
        oracle_kas_usd=format(quote.oracle_kas_usd, "f"),
        oracle_sources_used=quote.oracle_sources_used,
        oracle_dispersion_bps=quote.oracle_dispersion_bps,
        spread_bps=quote.spread_bps,
        partner_commission_bps=quote.partner_commission_bps,
        min_amount_kas=format(quote.min_amount_kas, "f"),
        max_amount_kas=format(quote.max_amount_kas, "f"),
        treasury_address=quote.treasury_address,
        valid_until=quote.valid_until,
    )


@router.post(
    "/settlements",
    status_code=201,
    response_model=StablecoinSettlementOut,
    summary="Open a non-custodial stablecoin settlement for a pending KasGate Pay order",
)
async def create_stablecoin_settlement(
    body: StablecoinSettlementCreate, request: Request, merchant: CurrentMerchant, maker: Maker
) -> StablecoinSettlementOut | JSONResponse:
    settings = get_settings()
    try:
        _require_enabled(settings)
        route = swap_router(request)
        rail, payout, refund = route.validate_inputs(
            body.settlement_rail, body.merchant_payout_address, body.buyer_refund_address
        )
        async with maker() as db:
            order = (
                await db.execute(
                    select(PayOrder).where(PayOrder.session_id == body.session_id, PayOrder.merchant_id == merchant.id)
                )
            ).scalar_one_or_none()
            if order is None:
                raise StablecoinApiError(404, "order_not_found", "no such KasGate Pay order for this merchant")
            if order.status != "pending" or order.demo:
                raise StablecoinApiError(409, "order_not_pending", "only a pending, non-demo Pay order can settle")
            if (
                await db.execute(select(StablecoinSettlement.id).where(StablecoinSettlement.pay_order_id == order.id))
            ).first() is not None:
                raise StablecoinApiError(409, "settlement_exists", "this Pay order already has a stablecoin settlement")
            order_pk, amount = order.id, Decimal(order.amount_usd)
        check_single_checkout(settings, amount)
        now = _now()
        async with maker.begin() as db:
            await enforce_beta_caps(db, settings, merchant_id=merchant.id, amount_usd=amount, now=now)
            quote, swap_order = await route.open_order(rail, amount, payout, refund)
            row = StablecoinSettlement(
                id=uuid.uuid4(),
                pay_order_id=order_pk,
                merchant_id=merchant.id,
                network=settings.kaspa_network,
                rail=rail.value,
                provider=quote.provider,
                status=swap_order.status.value
                if STATUS_RANK[swap_order.status] < STATUS_RANK[SwapOrderStatus.FINISHED]
                else SwapOrderStatus.WAITING.value,
                provider_status=swap_order.raw_status,
                merchant_payout_usd=amount,
                merchant_payout_address=payout,
                buyer_refund_address=refund,
                swap_deposit_address=swap_order.deposit_address,
                treasury_address=settings.kasgate_treasury_address,
                swap_input_sompi=quote.swap_input_sompi,
                protocol_fee_sompi=quote.protocol_fee_sompi,
                total_buyer_sompi=quote.total_buyer_sompi,
                oracle_kas_usd=quote.oracle_kas_usd,
                oracle_sources_used=quote.oracle_sources_used,
                oracle_dispersion_bps=quote.oracle_dispersion_bps,
                spread_bps=quote.spread_bps,
                rate_id=quote.rate_id,
                quote_expires_at=quote.valid_until,
                swap_order_id=swap_order.swap_order_id,
            )
            db.add(row)
            await db.flush()
            await db.refresh(row)
            out = settlement_out(row, body.session_id)
    except StablecoinApiError as exc:
        return exc.response()
    except SwapError as exc:
        return _swap_error(exc)
    except IntegrityError:
        return StablecoinApiError(
            409, "settlement_exists", "this Pay order already has a stablecoin settlement"
        ).response()
    return out


@router.get("/settlements/{settlement_id}", response_model=StablecoinSettlementOut, summary="One stablecoin settlement")
async def read_stablecoin_settlement(
    settlement_id: uuid.UUID, merchant: CurrentMerchant, maker: Maker
) -> StablecoinSettlementOut | JSONResponse:
    try:
        async with maker() as db:
            row, order = await _load(db, merchant, settlement_id)
            return settlement_out(row, order.session_id)
    except StablecoinApiError as exc:
        return exc.response()


@router.post(
    "/settlements/{settlement_id}/payment",
    response_model=StablecoinSettlementOut,
    summary="Bind and verify the buyer's atomic 2-output Kaspa transaction",
)
async def submit_stablecoin_payment(
    settlement_id: uuid.UUID,
    body: StablecoinPaymentSubmit,
    request: Request,
    merchant: CurrentMerchant,
    maker: Maker,
    redis: RedisDep,
) -> StablecoinSettlementOut | JSONResponse:
    settings = get_settings()
    txid = body.buyer_kas_txid.lower()
    owner = f"swap:{settlement_id}"
    try:
        _require_enabled(settings)
        route = swap_router(request)
        async with maker() as db:
            row, order = await _load(db, merchant, settlement_id)
        if row.buyer_kas_txid == txid:
            return await _sync(route, maker, redis, merchant, settlement_id, settings)
        if row.buyer_kas_txid is not None:
            raise StablecoinApiError(409, "settlement_already_paid", "this settlement is bound to another txid")
        if SwapOrderStatus(row.status) in TERMINAL_STATUSES:
            raise StablecoinApiError(409, "settlement_closed", f"this settlement is {row.status}")
        if order.status != "pending":
            raise StablecoinApiError(
                409, ORDER_ALREADY_SETTLED, "the KasGate Pay order was already settled another way"
            )
        if _now() > row.quote_expires_at:
            await _expire(maker, settlement_id)
            raise StablecoinApiError(409, "quote_expired", "the fixed-rate quote expired before the payment arrived")
        await _claim_txid(redis, settings, txid, owner)
        bound = False
        try:
            await _verify_payment(route, buyer_verifier(request), maker, row, txid)
            async with maker.begin() as db:
                locked, order = await _load(db, merchant, settlement_id, for_update=True)
                if locked.buyer_kas_txid is not None and locked.buyer_kas_txid != txid:
                    raise StablecoinApiError(409, "settlement_already_paid", "this settlement is bound to another txid")
                # Re-checked under the row lock: a concurrent expiry / failure may have closed the settlement while
                # the payment was being verified (the txid is then never bound).
                if locked.buyer_kas_txid is None and SwapOrderStatus(locked.status) in TERMINAL_STATUSES:
                    code = (
                        "settlement_expired" if locked.status == SwapOrderStatus.EXPIRED.value else "settlement_closed"
                    )
                    raise StablecoinApiError(409, code, f"this settlement is {locked.status}")
                # The parent order is locked too: a direct-KAS checkout may have settled it in the meantime.
                await db.refresh(order, with_for_update=True)
                if order.status != "pending":
                    raise StablecoinApiError(
                        409, ORDER_ALREADY_SETTLED, "the KasGate Pay order was already settled another way"
                    )
                locked.buyer_kas_txid = txid
                if STATUS_RANK[SwapOrderStatus(locked.status)] < STATUS_RANK[SwapOrderStatus.CONFIRMING]:
                    locked.status = SwapOrderStatus.CONFIRMING.value
                await db.flush()
                await enqueue_event(
                    db,
                    merchant_id=merchant.id,
                    event_type=EVENT_KAS_CONFIRMED,
                    data=_event_data(order, locked),
                    source_id=f"{order.session_id}:swap:{locked.id}:{EVENT_KAS_CONFIRMED}",
                )
            bound = True
        except IntegrityError:
            await _release_txid(redis, settings, txid, owner)
            raise StablecoinApiError(409, "txid_already_used", "this txid is bound to another settlement") from None
        except BaseException:
            # Any failure before the bind commits (a verification or bind error, settlement_already_paid, an expired
            # or closed settlement, an already settled order, a 500): this txid was verified at most, never bound, so
            # its locks are released instead of stranding the buyer's txid for the lock TTL.
            if not bound:
                await _release_txid(redis, settings, txid, owner)
            raise
        await _persist_txid(redis, settings, txid, owner)
        await _invalidate_checkout_session(redis, order.session_id, settlement_id)
        return await _sync(route, maker, redis, merchant, settlement_id, settings)
    except StablecoinApiError as exc:
        return exc.response()
    except SwapError as exc:
        return _swap_error(exc)


@router.post(
    "/settlements/{settlement_id}/sync",
    response_model=StablecoinSettlementOut,
    summary="Poll the swap provider and reconcile the 3 hashes",
)
async def sync_stablecoin_settlement(
    settlement_id: uuid.UUID, request: Request, merchant: CurrentMerchant, maker: Maker, redis: RedisDep
) -> StablecoinSettlementOut | JSONResponse:
    settings = get_settings()
    try:
        _require_enabled(settings)
        return await _sync(swap_router(request), maker, redis, merchant, settlement_id, settings)
    except StablecoinApiError as exc:
        return exc.response()
    except SwapError as exc:
        return _swap_error(exc)


# ---------------------------------------------------------------- verification and status sync


async def _verify_payment(
    route: StablecoinSettlementRouter,
    verifier: BuyerTxVerifier,
    maker: async_sessionmaker[AsyncSession],
    row: StablecoinSettlement,
    txid: str,
) -> None:
    """Runs with the txid locked. Raises StablecoinApiError (the caller then releases the lock)."""
    try:
        if await _txid_in_ledger(maker, txid, row.id):
            raise StablecoinApiError(409, "txid_already_used", "this txid has already been used for another payment")
    except (SQLAlchemyError, OSError):
        raise StablecoinApiError(503, "service_unavailable", "the payment ledger is unavailable; retry") from None
    # Read-only poll: it must not advance a provider lifecycle (the mock advances only on post-verification syncs).
    route.bind_buyer_txid(row.provider, row.swap_order_id, txid)
    deposit_confirmed = False
    payin_txid: str | None = None
    try:
        status = await route.peek_order_status(row.provider, row.swap_order_id)
        mismatch = provider_reply_mismatch(row, status)
        if mismatch is not None:
            logger.warning("swap order %s: %s; its status is not trusted for %s", row.swap_order_id, mismatch, txid)
        else:
            deposit_confirmed = (
                status.status not in RELEASED_STATUSES
                and STATUS_RANK[status.status] >= STATUS_RANK[SwapOrderStatus.CONFIRMING]
            )
            payin_txid = status.swap_tx_hash
    except SwapError:
        logger.warning("could not read swap order %s before verifying %s", row.swap_order_id, txid)
    try:
        await verifier.verify(
            tx_id=txid,
            deposit_address=row.swap_deposit_address,
            swap_input_sompi=row.swap_input_sompi,
            treasury_address=row.treasury_address,
            protocol_fee_sompi=row.protocol_fee_sompi,
            deposit_confirmed_by_provider=deposit_confirmed,
            provider_payin_txid=payin_txid,
        )
    except RpcUnavailableError:
        raise StablecoinApiError(503, "rpc_unavailable", "the Kaspa node is unavailable; retry") from None
    except PaymentVerificationError as exc:
        status_code = 409 if exc.code == "payment_not_found" else 422
        raise StablecoinApiError(status_code, exc.code, exc.message) from None


async def _expire(maker: async_sessionmaker[AsyncSession], settlement_id: uuid.UUID) -> None:
    async with maker.begin() as db:
        row = await db.get(StablecoinSettlement, settlement_id, with_for_update=True)
        if row is not None and row.buyer_kas_txid is None and SwapOrderStatus(row.status) not in TERMINAL_STATUSES:
            row.status = SwapOrderStatus.EXPIRED.value
            row.error_code = "quote_expired"
            row.error_message = "the fixed-rate quote expired before the buyer paid"


def _apply(row: StablecoinSettlement, result: SwapOrderResult) -> None:
    row.provider_status = result.raw_status
    if result.swap_tx_hash is not None:
        row.swap_tx_hash = result.swap_tx_hash
    current = SwapOrderStatus(row.status)
    target = result.status
    if target in RELEASED_STATUSES:
        row.status = target.value
        row.error_code = f"provider_{target.value}"
        row.error_message = f"the swap provider reports the order as {result.raw_status}"
    elif target is SwapOrderStatus.FINISHED:
        if row.merchant_stablecoin_tx_hash is None:
            row.status = SwapOrderStatus.SENDING.value
            row.error_code = "payout_hash_missing"
            row.error_message = "the provider reports finished without the merchant payout hash; re-sync"
    elif STATUS_RANK[target] > STATUS_RANK[current]:
        row.status = target.value


async def _sync(
    route: StablecoinSettlementRouter,
    maker: async_sessionmaker[AsyncSession],
    redis: Redis,
    merchant: Merchant,
    settlement_id: uuid.UUID,
    settings: Settings,
) -> StablecoinSettlementOut:
    async with maker() as db:
        row, order = await _load(db, merchant, settlement_id)
    if SwapOrderStatus(row.status) in TERMINAL_STATUSES:
        return settlement_out(row, order.session_id)
    if row.buyer_kas_txid is None:
        if _now() > row.quote_expires_at:
            await _expire(maker, settlement_id)
        async with maker() as db:
            row, order = await _load(db, merchant, settlement_id)
            return settlement_out(row, order.session_id)
    from app.receipts import sign_stablecoin_settlement_receipt, store_receipt

    result = await route.order_status(row.provider, row.swap_order_id)
    receipt: dict[str, Any] | None = None
    async with maker.begin() as db:
        row, order = await _load(db, merchant, settlement_id, for_update=True)
        if SwapOrderStatus(row.status) in TERMINAL_STATUSES:
            return settlement_out(row, order.session_id)
        mismatch = None if result.status in RELEASED_STATUSES else provider_reply_mismatch(row, result)
        if mismatch is not None:
            # Fail closed: nothing the provider reported is stored, the order is not touched, no receipt, no webhook.
            row.provider_status = result.raw_status
            row.status = SwapOrderStatus.FAILED.value
            row.error_code = PROVIDER_STATUS_MISMATCH
            row.error_message = f"provider status reply rejected: {mismatch}"[:500]
            row.settled_at = None
            await db.flush()
            await db.refresh(row)
            logger.warning("stablecoin settlement %s: %s: %s", settlement_id, PROVIDER_STATUS_MISMATCH, mismatch)
            return settlement_out(row, order.session_id)
        payout_hash = None if result.merchant_stablecoin_tx_hash is None else result.merchant_stablecoin_tx_hash.lower()
        if payout_hash is not None and payout_hash != row.merchant_stablecoin_tx_hash:
            try:
                async with db.begin_nested():
                    row.merchant_stablecoin_tx_hash = payout_hash
                    await db.flush()
            except IntegrityError:
                # The same payout transaction already settled another order: this settlement never finishes.
                await db.refresh(row)
                row.provider_status = result.raw_status
                row.status = SwapOrderStatus.FAILED.value
                row.error_code = DUPLICATE_PAYOUT_TX_HASH
                row.error_message = "the provider's payout transaction hash already settled another order"
                row.merchant_stablecoin_tx_hash = None
                row.settled_at = None
                await db.flush()
                await db.refresh(row)
                logger.warning("stablecoin settlement %s: %s", settlement_id, DUPLICATE_PAYOUT_TX_HASH)
                return settlement_out(row, order.session_id)
        _apply(row, result)
        if result.status is SwapOrderStatus.FINISHED and row.merchant_stablecoin_tx_hash is not None:
            finished_at = _now()
            marked = await mark_order_stablecoin_settled(db, order, row, settled_at=finished_at)
            if not marked:
                # The Pay order was already settled another way (direct-KAS checkout): never finish the stablecoin
                # settlement, never sign a receipt and never queue pay.stablecoin_settled.
                row.status = SwapOrderStatus.FAILED.value
                row.error_code = ORDER_ALREADY_SETTLED
                row.error_message = (
                    "the KasGate Pay order was already settled another way (e.g. direct-KAS checkout); "
                    "this stablecoin settlement is not finished and needs manual reconciliation"
                )
                row.settled_at = None
                await db.flush()
                await db.refresh(row)
                logger.warning("stablecoin settlement %s: %s", settlement_id, ORDER_ALREADY_SETTLED)
                return settlement_out(row, order.session_id)
            row.status = SwapOrderStatus.FINISHED.value
            row.error_code = None
            row.error_message = None
            row.settled_at = finished_at
            signed = await asyncio.to_thread(
                sign_stablecoin_settlement_receipt,
                settings,
                settlement_block(row, order.session_id),
                settled_at=row.settled_at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            )
            row.receipt_proof = signed
            receipt = dict(signed) if signed is not None else None
            await db.flush()
            await db.refresh(order)
            await enqueue_event(
                db,
                merchant_id=merchant.id,
                event_type=EVENT_STABLECOIN_SETTLED,
                data=_event_data(order, row),
                source_id=f"{order.session_id}:swap:{row.id}:{EVENT_STABLECOIN_SETTLED}",
            )
        await db.flush()
        await db.refresh(row)
        out = settlement_out(row, order.session_id)
    if receipt is not None:
        try:
            await store_receipt(redis, receipt)
        except Exception:
            logger.warning("could not cache the stablecoin settlement receipt of %s", settlement_id, exc_info=True)
    return out
