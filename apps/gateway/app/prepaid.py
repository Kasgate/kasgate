"""Prepaid credit (CONTRACT v2.11): deposit once on-chain, then pay calls priced below 0.6 KAS with signed debits.

Routes (all under /v1/prepaid):

* ``POST /deposits/quote`` (public, unpaid rate limit) -> 201 PrepaidDepositQuote: a nonce-bound kaspa-exact-v1
  challenge for a deposit TOTAL of at least 0.6 KAS, split by ``compute_fee_split`` exactly like a v1 payment
  (output 0 merchant, output 1 treasury, fee max(ceil(1.0 %), 0.2 KAS)). Stored as ``kasgate:prepaid:deposit:{nonce}``
  (its own namespace: a deposit challenge can never pay a /p call and a /p challenge can never fund a deposit).
* ``POST /deposits`` with ``PAYMENT-SIGNATURE`` -> 201 PrepaidDepositReceipt + ``PAYMENT-RESPONSE``. Same order as
  the v1 proxy: parse, load the stored deposit challenge, existing settlement (idempotent receipt or 409), pure
  ``engine.verify``, ``SET kasgate:noncelock:{nonce} NX`` then the SHARED ``SET kasgate:tx:{txId} NX``,
  ``resolve_inputs`` + ``settle``, then ONE transaction: settlement row (kaspa-exact-v1, fee > 0, treasury), balance
  upsert (credit = merchant share only) and the prepaid_deposits row (unique tx_id and settlement_id).
* ``POST /challenge`` (public, unpaid rate limit) -> 201 PrepaidChallenge: the exact text to sign for ONE debit.
* ``GET /balance?slug=&payer_address=`` (public spendable and expiry; everything else only when buyer-signed)
  -> PrepaidBalanceRead.
* ``GET /balances``, ``GET /deposits``, ``GET /debits`` [Bearer] -> the merchant's own prepaid ledger.

KasGate never holds the coins: the merchant and the treasury were paid on-chain by the deposit. Unused credit is a
merchant obligation, never a KasGate liability; there is no withdrawal route.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent_listings import buyer_visible_listing
from app.config import get_settings
from app.deps import PaymentVerifier, RateProvider, get_db_session, get_engine, get_http_client, get_oracle, get_redis
from app.fees import KASRELAY_FEE_BPS, X402_FEE_BPS_V2, endpoint_x402_fee_bps
from app.kaspa_types import validate_kaspa_address
from app.ledger import (
    credit_expiry,
    expire_balance_for,
    in_flight_debit_sompi,
    refundable_sompi,
    spendable_sompi,
)
from app.models import (
    PREPAID_DEBIT_DEBITED,
    PREPAID_DEBIT_REFUNDED,
    Endpoint,
    Merchant,
    PrepaidBalance,
    PrepaidDebit,
    PrepaidDeposit,
    Settlement,
)
from app.oracle import OracleUnavailableError, usd_value
from app.payments import PaymentVerificationError
from app.proxy import (
    REPLAY_LOCK_TTL_SECONDS,
    FeeRateMismatchError,
    RequestRejectedError,
    SettlementTerms,
    StoredPrepaidChallenge,
    UpstreamFailedError,
    _call_upstream,
    _dead_letter_settlement,
    _error,
    _find_settlement,
    _lookup_rate,
    _new_settlement,
    _payment_response_header,
    _prepaid_receipt_header,
    _record_debit_status,
    _release_payment_locks,
    _release_prepaid_lock,
    _settle_metered_debit,
    _settlement_payload,
    _verification_failure,
    lock_key,
    metered_charge,
    nonce_lock_key,
    payer_public_key,
    prepaid_challenge_key,
    prepaid_deposit_key,
    prepaid_nonce_lock_key,
    prepaid_only_error,
    prepaid_price,
    prepare_one_step_upstream,
    refund_prepaid_debit,
    verify_prepaid_signature,
)
from app.schemas import (
    HEADER_BALANCE_SIGNATURE,
    HEADER_BALANCE_TIMESTAMP,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_RECEIPT,
    HEADER_RESPONSE_HASH,
    PREPAID_BALANCE_READ_TOLERANCE_SECONDS,
    PREPAID_EMPTY_BODY_HASH,
    PROXY_PATH_PREFIX,
    PaymentRequired,
    PaymentSignature,
    PrepaidBalanceRead,
    PrepaidChallenge,
    PrepaidChallengeRequest,
    PrepaidDebitRead,
    PrepaidDepositQuote,
    PrepaidDepositQuoteRequest,
    PrepaidDepositRead,
    PrepaidDepositReceipt,
    PrepaidFundAndPayDebit,
    PrepaidFundAndPayRequest,
    PrepaidFundAndPayResponse,
    PrepaidFundAndPayUpstream,
    build_prepaid_balance_read_message,
    build_prepaid_debit_message,
    compute_fee_split,
    new_payment_nonce,
    prepaid_body_hash,
)
from app.security import RATE_LIMIT_UNPAID_PROXY, auth_domain, get_current_merchant, limit_by_ip
from app.webhooks import enqueue_event

logger = logging.getLogger("kasgate.prepaid")

router = APIRouter(prefix="/v1/prepaid", tags=["prepaid"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
DEPOSIT_PATH = "/v1/prepaid/deposits"


# ---------------------------------------------------------------- helpers


async def _active_endpoint(session: AsyncSession, slug: str) -> tuple[Endpoint, str] | None:
    row = (
        await session.execute(
            select(Endpoint, Merchant.kaspa_address)
            .join(Merchant, Merchant.id == Endpoint.merchant_id)
            .where(
                Endpoint.slug == slug,
                Endpoint.is_active.is_(True),
                Merchant.is_active.is_(True),
                buyer_visible_listing(),
            )
        )
    ).one_or_none()
    return None if row is None or row[1] is None else (row[0], row[1])


def _not_found(slug: str) -> JSONResponse:
    return _error(404, "endpoint_not_found", f"no active endpoint with slug '{slug}'")


def _not_p2pk() -> JSONResponse:
    return _error(
        400,
        "invalid_payment_header",
        "payer_address must be a P2PK Schnorr address (kaspa:q...): only its key can sign prepaid debits",
    )


async def _balance_of(session: AsyncSession, merchant_id: uuid.UUID, public_key: str) -> PrepaidBalance | None:
    return (
        await session.execute(
            select(PrepaidBalance).where(
                PrepaidBalance.merchant_id == merchant_id, PrepaidBalance.payer_public_key == public_key
            )
        )
    ).scalar_one_or_none()


class _CapBackstopError(Exception):
    """The conditional credit found the balance already at the cap: the settled deposit must not be credited."""


async def _lock_balance_row(
    session: AsyncSession, merchant_id: uuid.UUID, payer_address: str, public_key: str
) -> tuple[uuid.UUID, int]:
    """Lock the (merchant, key) balance row FOR UPDATE and return its id and balance.

    A zero row is inserted first (ON CONFLICT DO NOTHING) so a buyer's very first deposits serialize too: a second
    insert of the same unique key waits for the first transaction. The row is held until the deposit commits or
    rolls back, so two in-flight deposits for one key can never both pass the cap check.
    """
    await session.execute(
        pg_insert(PrepaidBalance)
        .values(
            id=uuid.uuid4(),
            merchant_id=merchant_id,
            payer_address=payer_address,
            payer_public_key=public_key,
            balance_sompi=0,
            deposited_sompi=0,
            debited_sompi=0,
        )
        .on_conflict_do_nothing(index_elements=[PrepaidBalance.merchant_id, PrepaidBalance.payer_public_key])
    )
    row = (
        await session.execute(
            select(PrepaidBalance.id, PrepaidBalance.balance_sompi)
            .where(PrepaidBalance.merchant_id == merchant_id, PrepaidBalance.payer_public_key == public_key)
            .with_for_update()
        )
    ).one()
    return row[0], int(row[1])


CAP_EXCEEDED_MESSAGE: Final = "deposit would exceed the prepaid balance cap; use a signed balance read for details"


def would_exceed_cap(*, balance: int, in_flight: int, credit: int, cap: int) -> bool:
    """The one cap rule for a deposit (quote and deposit alike): balance + in-flight debits + new credit > cap."""
    return balance + in_flight + credit > cap


def _cap_exceeded() -> JSONResponse:
    """422 without the balance, the cap or the credit: an unsigned caller must learn nothing beyond "over the cap"."""
    return _error(422, "prepaid_cap_exceeded", CAP_EXCEEDED_MESSAGE)


def _store_unavailable() -> JSONResponse:
    return _error(503, "service_unavailable", "prepaid store is temporarily unavailable")


def _receipt(deposit: PrepaidDeposit, slug: str) -> PrepaidDepositReceipt:
    return PrepaidDepositReceipt(
        deposit_id=deposit.id,
        tx_id=deposit.tx_id,
        slug=slug,
        merchant_id=deposit.merchant_id,
        payer_address=deposit.payer_address,
        deposit_sompi=str(deposit.deposit_sompi),
        fee_sompi=str(deposit.fee_sompi),
        credit_sompi=str(deposit.credit_sompi),
        created_at=deposit.created_at,
    )


def _balance_read(
    merchant_id: uuid.UUID, payer_address: str, balance: PrepaidBalance | None, *, totals: bool = True
) -> PrepaidBalanceRead:
    """`totals=False` (the unsigned public read) returns only `spendable_sompi` and `expires_at`; everything else
    is null. A signed read and merchant views fill every field.
    """
    if not totals:
        return PrepaidBalanceRead(
            merchant_id=None,
            payer_address=None,
            balance_sompi=None,
            deposited_sompi=None,
            debited_sompi=None,
            updated_at=None,
            refunded_sompi=None,
            expired_sompi=None,
            refund_hold_sompi=None,
            spendable_sompi=str(spendable_sompi(balance)),
            expires_at=None if balance is None else balance.expires_at,
        )
    return PrepaidBalanceRead(
        merchant_id=merchant_id,
        payer_address=payer_address if balance is None else balance.payer_address,
        balance_sompi=str(0 if balance is None else balance.balance_sompi),
        deposited_sompi=str(0 if balance is None else balance.deposited_sompi),
        debited_sompi=str(0 if balance is None else balance.debited_sompi),
        updated_at=None if balance is None else balance.updated_at,
        refunded_sompi=str(0 if balance is None else balance.refunded_sompi),
        expired_sompi=str(0 if balance is None else balance.expired_sompi),
        refund_hold_sompi=str(0 if balance is None else balance.refund_hold_sompi),
        spendable_sompi=str(spendable_sompi(balance)),
        expires_at=None if balance is None else balance.expires_at,
        credited_sompi=str(0 if balance is None else balance.credited_sompi),
        credit_balance_sompi=str(0 if balance is None else balance.credit_balance_sompi),
        refundable_sompi=str(refundable_sompi(balance)),
    )


_BALANCE_TIMESTAMP_RE: Final = re.compile(r"^[0-9]{1,12}$")
_BALANCE_SIGNATURE_RE: Final = re.compile(r"^[0-9a-f]{128}$")


def buyer_read_signed(
    request: Request,
    *,
    address: str,
    slug: str,
    public_key: str,
    build_message: Callable[..., str],
    required: bool = False,
    kind: str = "balance",
) -> bool | JSONResponse:
    """False when the request carries no signature (and `required` is False), True when it verifies, else a 401.

    The buyer signs `build_message` (balance-read or refunds-status-read) with the key behind `payer_address`; the
    timestamp must be within PREPAID_BALANCE_READ_TOLERANCE_SECONDS of now. A read only, so a replay inside the
    window reveals nothing the signer did not already choose to read. Used by GET /balance (optional) and
    GET /refunds/status (required). Same headers and 401 `invalid_balance_signature` shape for both.
    """
    stamp = request.headers.get(HEADER_BALANCE_TIMESTAMP)
    signature = request.headers.get(HEADER_BALANCE_SIGNATURE)
    if stamp is None and signature is None:
        if required:
            return _error(
                401,
                "invalid_balance_signature",
                f"send both {HEADER_BALANCE_TIMESTAMP} and {HEADER_BALANCE_SIGNATURE}",
            )
        return False
    if stamp is None or signature is None:
        return _error(
            401,
            "invalid_balance_signature",
            f"send both {HEADER_BALANCE_TIMESTAMP} and {HEADER_BALANCE_SIGNATURE}, or neither",
        )
    if not _BALANCE_TIMESTAMP_RE.fullmatch(stamp) or not _BALANCE_SIGNATURE_RE.fullmatch(signature.lower()):
        return _error(
            401,
            "invalid_balance_signature",
            f"{HEADER_BALANCE_TIMESTAMP} must be unix seconds and {HEADER_BALANCE_SIGNATURE} 128 hex characters",
        )
    timestamp = int(stamp)
    if abs(int(time.time()) - timestamp) > PREPAID_BALANCE_READ_TOLERANCE_SECONDS:
        return _error(401, "invalid_balance_signature", f"{kind} signature timestamp is outside the allowed window")
    message = build_message(domain=auth_domain(), address=address, slug=slug, timestamp=timestamp)
    if not verify_prepaid_signature(message, signature.lower(), public_key):
        return _error(401, "invalid_balance_signature", f"{kind} signature does not verify for payer_address")
    return True


def _balance_read_signed(request: Request, *, address: str, slug: str, public_key: str) -> bool | JSONResponse:
    """False when the request carries no balance signature (public read), True when it verifies, otherwise a 401."""
    return buyer_read_signed(
        request,
        address=address,
        slug=slug,
        public_key=public_key,
        build_message=build_prepaid_balance_read_message,
        required=False,
        kind="balance",
    )


# ---------------------------------------------------------------- deposits


@router.post(
    "/deposits/quote",
    status_code=status.HTTP_201_CREATED,
    response_model=PrepaidDepositQuote,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def quote_deposit(
    payload: PrepaidDepositQuoteRequest,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> Response:
    settings = get_settings()
    public_key = payer_public_key(payload.payer_address)
    if public_key is None:
        return _not_p2pk()
    try:
        found = await _active_endpoint(session, payload.slug)
        if found is None:
            return _not_found(payload.slug)
        endpoint, merchant_address = found
        balance = await _balance_of(session, endpoint.merchant_id, public_key)
    except SQLAlchemyError:
        logger.exception("prepaid balance lookup failed")
        return _store_unavailable()
    current = 0 if balance is None else balance.balance_sompi
    # KasRelay endpoints are billed at 150 bps; other endpoints at 100 bps.
    fee_bps = endpoint_x402_fee_bps(endpoint.agent_roles)
    split = compute_fee_split(payload.amount_sompi, fee_bps=fee_bps)
    try:
        # Same rule as deposit(): debits whose upstream call is still in flight count against the cap.
        in_flight = 0 if balance is None else await in_flight_debit_sompi(session, balance.id)
    except SQLAlchemyError:
        logger.exception("prepaid in-flight lookup failed")
        return _store_unavailable()
    if would_exceed_cap(
        balance=current, in_flight=in_flight, credit=split.merchant_sompi, cap=settings.prepaid_max_balance_sompi
    ):
        return _cap_exceeded()
    expires_at = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=settings.payment_max_age_seconds)
    required = PaymentRequired.for_endpoint(
        payload.amount_sompi, merchant_address, new_payment_nonce(), expires_at, fee_bps=fee_bps
    )
    record = json.dumps(
        {
            "slug": endpoint.slug,
            "payerAddress": payload.payer_address,
            "required": required.model_dump(mode="json", exclude_none=True),
        },
        sort_keys=True,
    )
    try:
        await redis.set(prepaid_deposit_key(required.nonce), record, ex=settings.payment_max_age_seconds)
    except RedisError:
        logger.exception("prepaid deposit challenge store unavailable")
        return _error(503, "service_unavailable", "prepaid deposits are temporarily unavailable")
    quote = PrepaidDepositQuote(
        slug=endpoint.slug,
        merchant_id=endpoint.merchant_id,
        payer_address=payload.payer_address,
        deposit_sompi=str(split.total_sompi),
        fee_sompi=str(split.fee_sompi),
        credit_sompi=str(split.merchant_sompi),
        required=required,
        deposit_url=f"{settings.public_base_url}{DEPOSIT_PATH}",
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=quote.model_dump(mode="json", exclude_none=True),
        headers={"Cache-Control": "no-store"},
    )


async def _load_deposit_challenge(redis: Redis, nonce: str) -> tuple[str, str, PaymentRequired] | None:
    raw = await redis.get(prepaid_deposit_key(nonce))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        slug = data["slug"]
        payer = data["payerAddress"]
        required = PaymentRequired.model_validate(data["required"])
    except (ValueError, KeyError, TypeError):
        logger.error("stored deposit challenge %s is unreadable", nonce, exc_info=True)
        return None
    if (
        not isinstance(slug, str)
        or not isinstance(payer, str)
        or required.fee_version != 2
        or required.nonce != nonce
        or required.expiresAt <= datetime.now(UTC)
    ):
        return None
    # The deposit handlers below accept the KasRelay rate only for KasRelay endpoints.
    if required.extra is None or required.extra.feeBps not in (X402_FEE_BPS_V2, KASRELAY_FEE_BPS):
        raise FeeRateMismatchError
    return slug, payer, required


async def _existing_deposit_response(
    session: AsyncSession, existing: Settlement, signature: PaymentSignature
) -> Response:
    """A deposit already settled: the same tx + nonce + payer gets its receipt again (idempotent), else 409."""
    deposit = (
        await session.execute(select(PrepaidDeposit).where(PrepaidDeposit.settlement_id == existing.id))
    ).scalar_one_or_none()
    if (
        deposit is None
        or existing.tx_id != signature.txId
        or existing.payment_nonce != signature.nonce
        or deposit.payer_address != signature.payerAddress
    ):
        return _error(409, "payment_replayed", "this transaction or payment nonce was already used")
    slug = (await session.execute(select(Endpoint.slug).where(Endpoint.id == existing.endpoint_id))).scalar_one()
    usd = existing.usd_value_at_settlement
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=_receipt(deposit, slug).model_dump(mode="json"),
        headers={
            HEADER_PAYMENT_RESPONSE: _payment_response_header(existing.tx_id, usd if usd is not None else Decimal(0))
        },
    )


@router.post(
    "/deposits",
    status_code=status.HTTP_201_CREATED,
    response_model=PrepaidDepositReceipt,
    responses={402: {"description": "payment missing, invalid or expired"}, 409: {"description": "replayed"}},
)
async def deposit(
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> Response:
    header = request.headers.get(HEADER_PAYMENT_SIGNATURE)
    if not header:
        return _error(
            402, "payment_required", f"send the paid deposit as {HEADER_PAYMENT_SIGNATURE}; quote it at /deposits/quote"
        )
    try:
        signature = PaymentSignature.from_header(header)
    except ValidationError as exc:
        description = str(exc).lower()
        code = "wrong_network" if "prefix" in description or "network" in description else "invalid_payment_header"
        return _error(402, code, f"{HEADER_PAYMENT_SIGNATURE} header is invalid")
    except ValueError:
        return _error(402, "invalid_payment_header", f"{HEADER_PAYMENT_SIGNATURE} header is malformed")
    tx_id, nonce = signature.txId, signature.nonce

    fee_mismatch = False
    try:
        challenge = await _load_deposit_challenge(redis, nonce)
    except FeeRateMismatchError:
        challenge = None
        fee_mismatch = True
    except RedisError:
        logger.exception("prepaid deposit challenge store unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    try:
        existing = await _find_settlement(session, tx_id, nonce)
        if existing is not None:
            return await _existing_deposit_response(session, existing, signature)
    except SQLAlchemyError:
        logger.exception("settlement lookup failed")
        return _store_unavailable()
    if fee_mismatch:
        return _error(402, "fee_rate_mismatch", "the deposit quote uses a different fee rate; request a new quote")
    if challenge is None:
        return _error(402, "payment_expired", "the deposit quote is unknown or has expired; request a new quote")
    slug, quoted_payer, required = challenge
    if signature.payerAddress != quoted_payer:
        return _error(
            402,
            "invalid_payment_header",
            "payerAddress is not the address the deposit was quoted for",
            required=required,
        )
    public_key = payer_public_key(signature.payerAddress)
    if public_key is None:
        return _error(402, "invalid_payment_header", "payerAddress must be a P2PK Schnorr address", required=required)
    try:
        found = await _active_endpoint(session, slug)
    except SQLAlchemyError:
        logger.exception("endpoint lookup failed")
        return _store_unavailable()
    if found is None:
        return _not_found(slug)
    endpoint, merchant_address = found
    if required.payTo != merchant_address:
        return _error(402, "payment_expired", "the merchant's payout address changed; request a new quote")
    if required.fee_bps != endpoint_x402_fee_bps(endpoint.agent_roles):
        return _error(402, "fee_rate_mismatch", "the deposit quote uses a different fee rate; request a new quote")

    # Pure checks first (outputs 0 merchant / 1 treasury exact, payload nonce, payerProof): nothing reaches a lock.
    try:
        pre_verified, tx = engine.verify(signature, required)
    except PaymentVerificationError as exc:
        return _verification_failure(exc, required)
    except Exception:
        logger.exception("unexpected failure while verifying deposit tx %s", tx_id)
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

    # Nonce claim, then the SHARED replay lock: one txId can never fund a deposit and also pay a call.
    tx_locked = False
    try:
        if await redis.set(nonce_lock_key(nonce), tx_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS):
            tx_locked = bool(await redis.set(lock_key(tx_id), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
            if not tx_locked:
                await redis.delete(nonce_lock_key(nonce))
    except RedisError:
        logger.exception("replay lock unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    if not tx_locked:
        return _error(409, "payment_replayed", "this transaction or payment nonce is already being processed")

    # Cap re-check under a row lock on the (merchant, key) balance, BEFORE anything reaches the node: quotes only
    # checked the balance of their own moment, so N quotes taken together would otherwise all be credited. The cap
    # is read *after* the lock so a mid-queue drop is a 422, not a settled-then-DLQ 503. In-flight debits (already
    # subtracted from the balance, still refundable if the upstream fails) are reserved so a later 5xx refund cannot
    # land the balance past the cap.
    try:
        balance_id, current = await _lock_balance_row(session, endpoint.merchant_id, signature.payerAddress, public_key)
        # Paid refunds and expiry lower balance_sompi (a refund hold stays in the balance until payout). Expire
        # overdue credit under this same row lock so the cap sees the post-expiry balance.
        await expire_balance_for(session, endpoint.merchant_id, public_key)
        current = int(
            (
                await session.execute(
                    select(PrepaidBalance.balance_sompi).where(
                        PrepaidBalance.merchant_id == endpoint.merchant_id,
                        PrepaidBalance.payer_public_key == public_key,
                    )
                )
            ).scalar_one()
        )
        in_flight = await in_flight_debit_sompi(session, balance_id)
        cap = get_settings().prepaid_max_balance_sompi
    except SQLAlchemyError:
        await session.rollback()
        await _release_payment_locks(redis, tx_id, nonce)
        logger.exception("prepaid balance lock failed")
        return _store_unavailable()
    if would_exceed_cap(balance=current, in_flight=in_flight, credit=required.merchant_amount_sompi, cap=cap):
        await session.rollback()
        await _release_payment_locks(redis, tx_id, nonce)
        return _cap_exceeded()

    try:
        await engine.resolve_inputs(signature, tx)
        verified = await engine.settle(tx, pre_verified, required)
    except PaymentVerificationError as exc:
        await session.rollback()
        await _release_payment_locks(redis, tx_id, nonce)
        return _verification_failure(exc, required)
    except Exception:
        await session.rollback()
        await _release_payment_locks(redis, tx_id, nonce)
        logger.exception("unexpected failure while settling deposit tx %s", tx_id)
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

    terms = SettlementTerms.for_v1(required)
    rate = await _lookup_rate(oracle, terms)
    settlement = _new_settlement(endpoint, merchant_address, terms, verified, rate, request)
    unrecorded = _settlement_payload(settlement, endpoint.slug)
    credit = verified.merchant_sompi
    try:
        session.add(settlement)
        await session.flush()
        # CONTRACT v2.13: overdue credit expires before new credit lands (idempotent if already expired under the
        # cap lock; also catches an expiry that matured during settle), and the new credit gets the policy expiry.
        await expire_balance_for(session, endpoint.merchant_id, public_key)
        _new_expiry, next_expiry = await credit_expiry(session, endpoint)
        # Backstop: the credit only applies while it keeps the balance (plus in-flight debits) within the cap. The
        # row is locked above, so a miss means the cap moved under a settled deposit: it is dead-lettered below,
        # never silently credited.
        credited = (
            await session.execute(
                update(PrepaidBalance)
                .where(
                    PrepaidBalance.merchant_id == endpoint.merchant_id,
                    PrepaidBalance.payer_public_key == public_key,
                    PrepaidBalance.balance_sompi + credit + in_flight <= get_settings().prepaid_max_balance_sompi,
                )
                .values(
                    balance_sompi=PrepaidBalance.balance_sompi + credit,
                    deposited_sompi=PrepaidBalance.deposited_sompi + credit,
                    expires_at=next_expiry,
                    updated_at=func.now(),
                )
                .returning(PrepaidBalance.id, PrepaidBalance.balance_sompi)
            )
        ).one_or_none()
        if credited is None:
            raise _CapBackstopError
        balance_id, balance = credited
        record = PrepaidDeposit(
            id=uuid.uuid4(),
            balance_id=balance_id,
            merchant_id=endpoint.merchant_id,
            settlement_id=settlement.id,
            tx_id=verified.tx_id,
            payer_address=signature.payerAddress,
            deposit_sompi=verified.total_sompi,
            fee_sompi=verified.fee_sompi,
            credit_sompi=credit,
            created_at=datetime.now(UTC),
        )
        session.add(record)
        await session.flush()
        await enqueue_event(
            session,
            merchant_id=endpoint.merchant_id,
            event_type="prepaid.deposit",
            data={
                "deposit_id": str(record.id),
                "settlement_id": str(settlement.id),
                "tx_id": verified.tx_id,
                "endpoint_slug": endpoint.slug,
                "payer_address": signature.payerAddress,
                "deposit_sompi": str(verified.total_sompi),
                "fee_sompi": str(verified.fee_sompi),
                "credit_sompi": str(credit),
                "balance_sompi": str(int(balance)),
            },
            source_id=str(record.id),
        )
        await session.commit()
    except _CapBackstopError:
        await session.rollback()
        logger.error("deposit tx %s settled but would exceed the prepaid cap; dead-lettered, not credited", tx_id)
        await _dead_letter_settlement(
            redis,
            json.dumps(
                {"prepaidDeposit": json.loads(unrecorded), "reason": "prepaid_cap_exceeded", "creditSompi": credit},
                sort_keys=True,
            ),
        )
        return _error(503, "service_unavailable", "payment was accepted but could not be credited; contact support")
    except IntegrityError:
        await session.rollback()
        logger.error("deposit tx %s (nonce %s) conflicts with an existing settlement", tx_id, nonce, exc_info=True)
        return _error(409, "payment_replayed", "this transaction or payment nonce was already used")
    except SQLAlchemyError:
        await session.rollback()
        logger.error("deposit tx %s was accepted by the node but could not be recorded", tx_id, exc_info=True)
        await _dead_letter_settlement(redis, json.dumps({"prepaidDeposit": json.loads(unrecorded)}, sort_keys=True))
        return _error(503, "service_unavailable", "payment was accepted but could not be recorded; contact support")

    try:
        await redis.getdel(prepaid_deposit_key(nonce))
    except RedisError:
        logger.warning("could not consume deposit challenge %s; unique keys still block reuse", nonce)
    usd = settlement.usd_value_at_settlement
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=_receipt(record, endpoint.slug).model_dump(mode="json"),
        headers={
            HEADER_PAYMENT_RESPONSE: _payment_response_header(verified.tx_id, usd if usd is not None else Decimal(0))
        },
    )


# ---------------------------------------------------------------- one-step fund-and-pay (Wave 3.2)

ONE_STEP_IDEMPOTENCY_TTL_SECONDS: Final = 86_400
ONE_STEP_LOCK_TTL_SECONDS: Final = 60
ONE_STEP_WAIT_SECONDS: Final = 3.0


def _prepaid_one_step_lock_key(idempotency_key: str) -> str:
    return f"kasgate:idempotency:prepaid_fund_and_pay:lock:{idempotency_key}"


def _prepaid_one_step_result_key(idempotency_key: str) -> str:
    return f"kasgate:idempotency:prepaid_fund_and_pay:result:{idempotency_key}"


def _prepaid_one_step_request_hash(
    *,
    tx_id: str,
    deposit_nonce: str,
    payer_address: str,
    payload: PrepaidFundAndPayRequest,
    body_hash: str,
) -> str:
    canonical = json.dumps(
        {
            "tx_id": tx_id,
            "deposit_nonce": deposit_nonce,
            "payer_address": payer_address,
            "slug": payload.slug,
            "method": payload.method,
            "path": payload.path,
            "headers": sorted((k.lower(), v) for k, v in payload.headers.items()),
            "body_hash": body_hash,
            "debit_nonce": payload.debit_nonce,
            "debit_expires_at": payload.debit_expires_at.astimezone(UTC).isoformat(),
            "debit_signature": payload.debit_signature,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _cached_one_step_response(raw: str | bytes, request_hash: str) -> JSONResponse | None:
    try:
        cached = json.loads(raw)
        stored_hash = cached["request_hash"]
        status_code = int(cached["status_code"])
        body = cached["body"]
        headers = dict(cached.get("headers") or {})
    except (ValueError, KeyError, TypeError):
        return None
    if stored_hash != request_hash:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error": "idempotency_conflict",
                "message": "idempotency_key was already used with a different fund-and-pay payload",
            },
        )
    headers["X-KasGate-Idempotent-Replay"] = "true"
    return JSONResponse(status_code=status_code, content=body, headers=headers)


async def _cache_one_step_response(
    redis: Redis,
    idempotency_key: str,
    request_hash: str,
    status_code: int,
    body: dict[str, object],
    headers: dict[str, str],
) -> None:
    record = json.dumps(
        {"request_hash": request_hash, "status_code": status_code, "body": body, "headers": headers},
        sort_keys=True,
    )
    try:
        await redis.set(_prepaid_one_step_result_key(idempotency_key), record, ex=ONE_STEP_IDEMPOTENCY_TTL_SECONDS)
    except RedisError:
        logger.warning("could not cache prepaid fund-and-pay idempotency result for %s", idempotency_key)


@router.post(
    "/fund-and-pay",
    status_code=status.HTTP_201_CREATED,
    response_model=PrepaidFundAndPayResponse,
    responses={
        402: {"description": "payment missing, invalid, expired, or debit signature invalid"},
        409: {"description": "replayed transaction/nonce or idempotency conflict"},
    },
)
async def fund_and_pay(
    request: Request,
    payload: PrepaidFundAndPayRequest,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> Response:
    """One-step prepaid vault fund-and-pay: verify deposit, credit balance, debit first call, and proxy upstream."""
    header = request.headers.get(HEADER_PAYMENT_SIGNATURE)
    if not header:
        return _error(
            402,
            "payment_required",
            f"send the paid deposit as {HEADER_PAYMENT_SIGNATURE}; quote it at /v1/prepaid/deposits/quote",
        )
    try:
        signature = PaymentSignature.from_header(header)
    except ValidationError as exc:
        description = str(exc).lower()
        code = "wrong_network" if "prefix" in description or "network" in description else "invalid_payment_header"
        return _error(402, code, f"{HEADER_PAYMENT_SIGNATURE} header is invalid")
    except ValueError:
        return _error(402, "invalid_payment_header", f"{HEADER_PAYMENT_SIGNATURE} header is malformed")

    raw_body = b"" if payload.body is None else payload.body.encode("utf-8")
    body_hash = prepaid_body_hash(raw_body)
    req_hash = _prepaid_one_step_request_hash(
        tx_id=signature.txId,
        deposit_nonce=signature.nonce,
        payer_address=signature.payerAddress,
        payload=payload,
        body_hash=body_hash,
    )
    res_key = _prepaid_one_step_result_key(payload.idempotency_key)
    idem_lock_key = _prepaid_one_step_lock_key(payload.idempotency_key)

    try:
        cached_raw = await redis.get(res_key)
    except RedisError:
        logger.exception("prepaid fund-and-pay idempotency store unavailable")
        return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
    if cached_raw is not None:
        cached_resp = _cached_one_step_response(cached_raw, req_hash)
        if cached_resp is not None:
            return cached_resp

    lock_acquired = False
    try:
        lock_acquired = bool(await redis.set(idem_lock_key, "1", nx=True, ex=ONE_STEP_LOCK_TTL_SECONDS))
    except RedisError:
        logger.exception("prepaid fund-and-pay idempotency lock unavailable")
        return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")

    if not lock_acquired:
        deadline = time.monotonic() + ONE_STEP_WAIT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            try:
                cached_raw = await redis.get(res_key)
            except RedisError:
                return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
            if cached_raw is not None:
                cached_resp = _cached_one_step_response(cached_raw, req_hash)
                if cached_resp is not None:
                    return cached_resp
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error": "idempotency_in_progress",
                "message": "a fund-and-pay request with this idempotency_key is already in progress",
            },
        )

    try:
        # Double-check result cache after acquiring the idempotency lock.
        try:
            cached_raw = await redis.get(res_key)
        except RedisError:
            return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
        if cached_raw is not None:
            cached_resp = _cached_one_step_response(cached_raw, req_hash)
            if cached_resp is not None:
                return cached_resp

        tx_id, deposit_nonce = signature.txId, signature.nonce
        fee_mismatch = False
        try:
            challenge = await _load_deposit_challenge(redis, deposit_nonce)
        except FeeRateMismatchError:
            challenge = None
            fee_mismatch = True
        except RedisError:
            logger.exception("prepaid deposit challenge store unavailable")
            return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
        try:
            existing_settlement = await _find_settlement(session, tx_id, deposit_nonce)
            if existing_settlement is not None:
                return _error(409, "payment_replayed", "this transaction or payment nonce was already used")
            existing_debit = (
                await session.execute(select(PrepaidDebit.id).where(PrepaidDebit.nonce == payload.debit_nonce))
            ).first()
            if existing_debit is not None:
                return _error(409, "payment_replayed", "this prepaid debit nonce was already used")
        except SQLAlchemyError:
            logger.exception("settlement/debit lookup failed")
            return _store_unavailable()

        if fee_mismatch:
            return _error(402, "fee_rate_mismatch", "the deposit quote uses a different fee rate; request a new quote")
        if challenge is None:
            return _error(402, "payment_expired", "the deposit quote is unknown or has expired; request a new quote")
        quoted_slug, quoted_payer, required = challenge
        if quoted_slug != payload.slug:
            return _error(402, "invalid_payment_header", "slug does not match the quoted deposit", required=required)
        if signature.payerAddress != quoted_payer:
            return _error(
                402,
                "invalid_payment_header",
                "payerAddress is not the address the deposit was quoted for",
                required=required,
            )
        public_key = payer_public_key(signature.payerAddress)
        if public_key is None:
            return _error(
                402, "invalid_payment_header", "payerAddress must be a P2PK Schnorr address", required=required
            )

        try:
            found = await _active_endpoint(session, payload.slug)
        except SQLAlchemyError:
            logger.exception("endpoint lookup failed")
            return _store_unavailable()
        if found is None:
            return _not_found(payload.slug)
        endpoint, merchant_address = found
        if required.payTo != merchant_address:
            return _error(402, "payment_expired", "the merchant's payout address changed; request a new quote")
        if required.fee_bps != endpoint_x402_fee_bps(endpoint.agent_roles):
            return _error(402, "fee_rate_mismatch", "the deposit quote uses a different fee rate; request a new quote")
        if payload.method not in endpoint.allowed_methods:
            return _error(
                405,
                "method_not_allowed",
                f"{payload.method} is not allowed on this endpoint",
                headers={"Allow": ", ".join(sorted(endpoint.allowed_methods))},
            )

        now = datetime.now(UTC)
        max_expiry = now + timedelta(seconds=get_settings().payment_max_age_seconds + 60)
        if payload.debit_expires_at <= now or payload.debit_expires_at > max_expiry:
            return _error(402, "payment_expired", "debit_expires_at is expired or outside the allowed window")

        try:
            call_amount, call_rate = await prepaid_price(endpoint, oracle)
        except OracleUnavailableError as exc:
            logger.warning("USD price unavailable for prepaid fund-and-pay %s: %s", endpoint.slug, exc)
            return _error(503, "price_unavailable", "KAS/USD price is temporarily unavailable")
        except ValueError as exc:
            logger.error("endpoint %s cannot be priced: %s", endpoint.slug, exc)
            return _error(503, "service_unavailable", "endpoint price is not currently payable")

        # Verify the buyer's signed first debit BEFORE verifying/settling on-chain so a bad debit fails closed.
        debit_message = build_prepaid_debit_message(
            domain=auth_domain(),
            address=signature.payerAddress,
            merchant_id=endpoint.merchant_id,
            method=payload.method,
            path=payload.path,
            body_hash=body_hash,
            amount_sompi=call_amount,
            nonce=payload.debit_nonce,
            expires_at=payload.debit_expires_at,
        )
        if not verify_prepaid_signature(debit_message, payload.debit_signature, public_key):
            return _error(
                402,
                "invalid_payment_header",
                "debit_signature is not a valid signature by the depositing key over this first call",
                required=required,
            )

        # Prepare upstream request BEFORE touching the chain so SSRF/bad paths fail closed with nothing settled.
        prefix = f"{PROXY_PATH_PREFIX}/{endpoint.slug}"
        path_and_query = payload.path[len(prefix) :]
        raw_subpath, _, query = path_and_query.partition("?")
        path_suffix = raw_subpath.lstrip("/")
        try:
            prepared = await prepare_one_step_upstream(endpoint, path_suffix, query, raw_body, payload.headers)
        except RequestRejectedError as exc:
            return _error(exc.status_code, exc.error, exc.message)

        # Pure on-chain tx checks (exact merchant + treasury outputs, payload nonce, payerProof).
        try:
            pre_verified, tx = engine.verify(signature, required)
        except PaymentVerificationError as exc:
            return _verification_failure(exc, required)
        except Exception:
            logger.exception("unexpected failure while verifying one-step deposit tx %s", tx_id)
            return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

        # Claim deposit nonce, tx replay lock, and debit nonce lock together.
        tx_locked = False
        debit_locked = False
        try:
            if await redis.set(nonce_lock_key(deposit_nonce), tx_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS):
                tx_locked = bool(await redis.set(lock_key(tx_id), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
                if tx_locked:
                    debit_locked = bool(
                        await redis.set(
                            prepaid_nonce_lock_key(payload.debit_nonce), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS
                        )
                    )
                    if not debit_locked:
                        await _release_payment_locks(redis, tx_id, deposit_nonce)
                else:
                    await redis.delete(nonce_lock_key(deposit_nonce))
        except RedisError:
            logger.exception("replay lock unavailable")
            return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
        if not tx_locked or not debit_locked:
            return _error(409, "payment_replayed", "this transaction or payment nonce is already being processed")

        # Lock balance row and verify cap + sufficiency BEFORE broadcasting/settling on-chain.
        try:
            balance_id, _current = await _lock_balance_row(
                session, endpoint.merchant_id, signature.payerAddress, public_key
            )
            await expire_balance_for(session, endpoint.merchant_id, public_key)
            bal_row = (
                await session.execute(
                    select(
                        PrepaidBalance.balance_sompi,
                        PrepaidBalance.refund_hold_sompi,
                        PrepaidBalance.credit_balance_sompi,
                    ).where(
                        PrepaidBalance.merchant_id == endpoint.merchant_id,
                        PrepaidBalance.payer_public_key == public_key,
                    )
                )
            ).one()
            current_balance = int(bal_row[0])
            current_hold = int(bal_row[1])
            credit_before = int(bal_row[2])
            in_flight = await in_flight_debit_sompi(session, balance_id)
            cap = get_settings().prepaid_max_balance_sompi
        except SQLAlchemyError:
            await session.rollback()
            await _release_payment_locks(redis, tx_id, deposit_nonce)
            await _release_prepaid_lock(redis, payload.debit_nonce)
            logger.exception("prepaid balance lock failed")
            return _store_unavailable()

        if would_exceed_cap(
            balance=current_balance, in_flight=in_flight, credit=required.merchant_amount_sompi, cap=cap
        ):
            await session.rollback()
            await _release_payment_locks(redis, tx_id, deposit_nonce)
            await _release_prepaid_lock(redis, payload.debit_nonce)
            return _cap_exceeded()

        spendable_after_deposit = (current_balance - current_hold) + required.merchant_amount_sompi
        if spendable_after_deposit < call_amount:
            await session.rollback()
            await _release_payment_locks(redis, tx_id, deposit_nonce)
            await _release_prepaid_lock(redis, payload.debit_nonce)
            return _error(
                402,
                "insufficient_balance",
                "deposit credit plus spendable balance does not cover the first call amount",
                required=required,
            )

        # Settle deposit on-chain.
        try:
            await engine.resolve_inputs(signature, tx)
            verified = await engine.settle(tx, pre_verified, required)
        except PaymentVerificationError as exc:
            await session.rollback()
            await _release_payment_locks(redis, tx_id, deposit_nonce)
            await _release_prepaid_lock(redis, payload.debit_nonce)
            return _verification_failure(exc, required)
        except Exception:
            await session.rollback()
            await _release_payment_locks(redis, tx_id, deposit_nonce)
            await _release_prepaid_lock(redis, payload.debit_nonce)
            logger.exception("unexpected failure while settling one-step deposit tx %s", tx_id)
            return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

        terms = SettlementTerms.for_v1(required)
        rate = await _lookup_rate(oracle, terms)
        settlement = _new_settlement(endpoint, merchant_address, terms, verified, rate, request)
        unrecorded = _settlement_payload(settlement, endpoint.slug)
        credit = verified.merchant_sompi
        from_credit = min(call_amount, credit_before)
        debit_id = uuid.uuid4()

        # Atomic DB transaction: settlement + deposit credit + first debit.
        try:
            session.add(settlement)
            await session.flush()
            await expire_balance_for(session, endpoint.merchant_id, public_key)
            _new_expiry, next_expiry = await credit_expiry(session, endpoint)
            credited = (
                await session.execute(
                    update(PrepaidBalance)
                    .where(
                        PrepaidBalance.merchant_id == endpoint.merchant_id,
                        PrepaidBalance.payer_public_key == public_key,
                        PrepaidBalance.balance_sompi + credit + in_flight <= get_settings().prepaid_max_balance_sompi,
                        PrepaidBalance.balance_sompi + credit - PrepaidBalance.refund_hold_sompi >= call_amount,
                    )
                    .values(
                        balance_sompi=PrepaidBalance.balance_sompi + credit - call_amount,
                        deposited_sompi=PrepaidBalance.deposited_sompi + credit,
                        debited_sompi=PrepaidBalance.debited_sompi + call_amount,
                        credit_balance_sompi=PrepaidBalance.credit_balance_sompi - from_credit,
                        expires_at=next_expiry,
                        updated_at=func.now(),
                    )
                    .returning(PrepaidBalance.id, PrepaidBalance.balance_sompi)
                )
            ).one_or_none()
            if credited is None:
                raise _CapBackstopError
            bal_id, balance_after_debit = credited
            deposit_record = PrepaidDeposit(
                id=uuid.uuid4(),
                balance_id=bal_id,
                merchant_id=endpoint.merchant_id,
                settlement_id=settlement.id,
                tx_id=verified.tx_id,
                payer_address=signature.payerAddress,
                deposit_sompi=verified.total_sompi,
                fee_sompi=verified.fee_sompi,
                credit_sompi=credit,
                created_at=datetime.now(UTC),
            )
            session.add(deposit_record)
            debit_record = PrepaidDebit(
                id=debit_id,
                balance_id=bal_id,
                merchant_id=endpoint.merchant_id,
                endpoint_id=endpoint.id,
                nonce=payload.debit_nonce,
                payer_address=signature.payerAddress,
                amount_sompi=call_amount,
                credit_sompi=from_credit,
                kas_usd_rate=call_rate,
                usd_value=None if call_rate is None else usd_value(call_amount, call_rate),
                status=PREPAID_DEBIT_DEBITED,
                request_method=payload.method,
                request_path=payload.path,
                body_hash=None if body_hash == PREPAID_EMPTY_BODY_HASH else body_hash,
                created_at=datetime.now(UTC),
            )
            session.add(debit_record)
            await session.flush()
            await enqueue_event(
                session,
                merchant_id=endpoint.merchant_id,
                event_type="prepaid.deposit",
                data={
                    "deposit_id": str(deposit_record.id),
                    "settlement_id": str(settlement.id),
                    "tx_id": verified.tx_id,
                    "endpoint_slug": endpoint.slug,
                    "payer_address": signature.payerAddress,
                    "deposit_sompi": str(verified.total_sompi),
                    "fee_sompi": str(verified.fee_sompi),
                    "credit_sompi": str(credit),
                    "balance_sompi": str(int(balance_after_debit) + call_amount),
                },
                source_id=str(deposit_record.id),
            )
            await enqueue_event(
                session,
                merchant_id=endpoint.merchant_id,
                event_type="prepaid.debit",
                data={
                    "debit_id": str(debit_id),
                    "endpoint_id": str(endpoint.id),
                    "endpoint_slug": endpoint.slug,
                    "payer_address": signature.payerAddress,
                    "amount_sompi": str(call_amount),
                    "balance_sompi": str(int(balance_after_debit)),
                    "kas_usd_rate": None if call_rate is None else format(call_rate, "f"),
                    "request_method": payload.method,
                    "request_path": payload.path,
                },
                source_id=str(debit_id),
            )
            await session.commit()
        except _CapBackstopError:
            await session.rollback()
            logger.error("one-step deposit tx %s settled but failed cap/balance backstop; dead-lettered", tx_id)
            await _dead_letter_settlement(
                redis,
                json.dumps(
                    {"prepaidDeposit": json.loads(unrecorded), "reason": "prepaid_cap_exceeded", "creditSompi": credit},
                    sort_keys=True,
                ),
            )
            return _error(503, "service_unavailable", "payment was accepted but could not be credited; contact support")
        except IntegrityError:
            await session.rollback()
            return _error(409, "payment_replayed", "this transaction or payment nonce was already used")
        except SQLAlchemyError:
            await session.rollback()
            logger.error("one-step deposit tx %s accepted by node but DB commit failed", tx_id, exc_info=True)
            await _dead_letter_settlement(redis, json.dumps({"prepaidDeposit": json.loads(unrecorded)}, sort_keys=True))
            return _error(503, "service_unavailable", "payment was accepted but could not be recorded; contact support")

        try:
            await redis.getdel(prepaid_deposit_key(deposit_nonce))
        except RedisError:
            logger.warning("could not consume deposit challenge %s; unique keys still block reuse", deposit_nonce)

        usd = settlement.usd_value_at_settlement
        payment_resp_hdr = _payment_response_header(verified.tx_id, usd if usd is not None else Decimal(0))
        deposit_receipt = _receipt(deposit_record, endpoint.slug)
        balance_now = int(balance_after_debit)

        # Call upstream seller and apply existing failed-delivery rules (refund debit on 5xx/connect error).
        metering: tuple[int, int, str] | None = None
        started = time.monotonic()
        try:
            upstream_result = await _call_upstream(client, payload.method, prepared)
        except UpstreamFailedError as exc:
            logger.warning("upstream failure for one-step prepaid debit %s: %s", debit_id, exc)
            refunded = await refund_prepaid_debit(session, redis, debit_id, None)
            debit_status = PREPAID_DEBIT_DEBITED if refunded is None else PREPAID_DEBIT_REFUNDED
            final_balance = balance_now if refunded is None else refunded
            receipt_hdr = _prepaid_receipt_header(
                debit_id, payload.debit_nonce, call_amount, final_balance, debit_status
            )
            resp_headers = {
                HEADER_PAYMENT_RESPONSE: payment_resp_hdr,
                HEADER_PREPAID_RECEIPT: receipt_hdr,
            }
            resp_model = PrepaidFundAndPayResponse(
                idempotency_key=payload.idempotency_key,
                deposit=deposit_receipt,
                debit=PrepaidFundAndPayDebit(
                    debit_id=debit_id,
                    nonce=payload.debit_nonce,
                    amount_sompi=str(call_amount),
                    balance_sompi=str(final_balance),
                    status=debit_status,
                ),
                upstream=None,
            )
            body_dict = resp_model.model_dump(mode="json")
            await _cache_one_step_response(
                redis, payload.idempotency_key, req_hash, status.HTTP_502_BAD_GATEWAY, body_dict, resp_headers
            )
            return JSONResponse(status_code=status.HTTP_502_BAD_GATEWAY, content=body_dict, headers=resp_headers)

        if upstream_result.status_code >= 500:
            refunded = await refund_prepaid_debit(session, redis, debit_id, upstream_result.status_code)
            debit_status = PREPAID_DEBIT_DEBITED if refunded is None else PREPAID_DEBIT_REFUNDED
            final_balance = balance_now if refunded is None else refunded
            http_status = upstream_result.status_code
        elif endpoint.pricing_mode == "metered":
            units, charged = metered_charge(
                endpoint,
                request_bytes=len(prepared.body),
                response_bytes=len(upstream_result.body),
                elapsed_seconds=time.monotonic() - started,
            )
            settled_bal = await _settle_metered_debit(session, debit_id, charged, upstream_result.status_code)
            if settled_bal is None:
                await _record_debit_status(session, debit_id, upstream_result.status_code)
                charged = call_amount
                final_balance = balance_now
            else:
                final_balance = settled_bal
            debit_status = PREPAID_DEBIT_DEBITED
            metering = (units, charged, endpoint.unit or "")
            http_status = status.HTTP_201_CREATED
        else:
            await _record_debit_status(session, debit_id, upstream_result.status_code)
            debit_status = PREPAID_DEBIT_DEBITED
            final_balance = balance_now
            http_status = status.HTTP_201_CREATED

        response_sha256 = hashlib.sha256(upstream_result.body).hexdigest()
        receipt_hdr = _prepaid_receipt_header(
            debit_id, payload.debit_nonce, call_amount, final_balance, debit_status, metering
        )
        resp_headers = {
            HEADER_PAYMENT_RESPONSE: payment_resp_hdr,
            HEADER_PREPAID_RECEIPT: receipt_hdr,
            HEADER_RESPONSE_HASH: response_sha256,
        }
        upstream_headers = {k: v for k, v in upstream_result.headers}
        resp_model = PrepaidFundAndPayResponse(
            idempotency_key=payload.idempotency_key,
            deposit=deposit_receipt,
            debit=PrepaidFundAndPayDebit(
                debit_id=debit_id,
                nonce=payload.debit_nonce,
                amount_sompi=str(call_amount),
                balance_sompi=str(final_balance),
                status=debit_status,
                charged_sompi=None if metering is None else str(metering[1]),
                units=None if metering is None else metering[0],
                unit=None if metering is None else metering[2],
            ),
            upstream=PrepaidFundAndPayUpstream(
                status_code=upstream_result.status_code,
                headers=upstream_headers,
                body=upstream_result.body.decode("utf-8", errors="replace"),
                response_sha256=response_sha256,
            ),
        )
        body_dict = resp_model.model_dump(mode="json")
        await _cache_one_step_response(redis, payload.idempotency_key, req_hash, http_status, body_dict, resp_headers)
        return JSONResponse(status_code=http_status, content=body_dict, headers=resp_headers)
    finally:
        try:
            await redis.delete(idem_lock_key)
        except RedisError:
            logger.warning("could not release prepaid fund-and-pay lock for %s", payload.idempotency_key)


# ---------------------------------------------------------------- debit challenges and balances


@router.post(
    "/challenge",
    status_code=status.HTTP_201_CREATED,
    response_model=PrepaidChallenge,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def debit_challenge(
    payload: PrepaidChallengeRequest,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> Response:
    settings = get_settings()
    public_key = payer_public_key(payload.payer_address)
    if public_key is None:
        return _not_p2pk()
    try:
        found = await _active_endpoint(session, payload.slug)
    except SQLAlchemyError:
        logger.exception("endpoint lookup failed")
        return _store_unavailable()
    if found is None:
        return _not_found(payload.slug)
    endpoint, merchant_address = found
    if payload.method not in endpoint.allowed_methods:
        return _error(
            405,
            "method_not_allowed",
            f"{payload.method} is not allowed on this endpoint",
            headers={"Allow": ", ".join(sorted(endpoint.allowed_methods))},
        )
    try:
        amount, rate = await prepaid_price(endpoint, oracle)
    except OracleUnavailableError as exc:
        logger.warning("USD price unavailable for prepaid challenge %s: %s", endpoint.slug, exc)
        return _error(503, "price_unavailable", "KAS/USD price is temporarily unavailable")
    except ValueError as exc:
        logger.error("endpoint %s cannot be priced: %s", endpoint.slug, exc)
        return _error(503, "service_unavailable", "endpoint price is not currently payable")
    try:
        balance = await _balance_of(session, endpoint.merchant_id, public_key)
    except SQLAlchemyError:
        logger.exception("prepaid balance lookup failed")
        return _store_unavailable()
    current = spendable_sompi(balance)
    if current < amount:
        return await prepaid_only_error(
            endpoint,
            merchant_address,
            oracle,
            "insufficient_balance",
            f"the spendable prepaid balance ({current} sompi) does not cover this call ({amount} sompi); deposit first",
            amount_sompi=amount,
        )
    nonce = new_payment_nonce()
    stored = StoredPrepaidChallenge(
        slug=endpoint.slug,
        merchant_id=endpoint.merchant_id,
        payer_address=payload.payer_address,
        payer_public_key=public_key,
        method=payload.method,
        path=payload.path,
        body_hash=payload.body_hash,
        amount_sompi=amount,
        kas_usd_rate=rate,
        expires_at=datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=settings.payment_max_age_seconds),
    )
    try:
        await redis.set(prepaid_challenge_key(nonce), stored.to_json(), ex=settings.payment_max_age_seconds)
    except RedisError:
        logger.exception("prepaid challenge store unavailable")
        return _error(503, "service_unavailable", "prepaid debits are temporarily unavailable")
    challenge = PrepaidChallenge(
        nonce=nonce,
        message=stored.message(nonce),
        slug=endpoint.slug,
        merchant_id=endpoint.merchant_id,
        payer_address=payload.payer_address,
        method=payload.method,
        path=payload.path,
        body_hash=payload.body_hash,
        amount_sompi=str(amount),
        kas_usd_rate=None if rate is None else format(rate, "f"),
        balance_sompi=str(current),
        expires_at=stored.expires_at,
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=challenge.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/balance",
    response_model=PrepaidBalanceRead,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def read_balance(
    request: Request,
    session: DbSession,
    slug: Annotated[str, Query(min_length=3, max_length=64, pattern=r"^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$")],
    payer_address: Annotated[str, Query(min_length=10, max_length=100)],
) -> Response:
    try:
        address = validate_kaspa_address(payer_address)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    public_key = payer_public_key(address)
    if public_key is None:
        return _not_p2pk()
    signed = _balance_read_signed(request, address=address, slug=slug, public_key=public_key)
    if isinstance(signed, JSONResponse):
        return signed
    try:
        found = await _active_endpoint(session, slug)
        if found is None:
            return _not_found(slug)
        endpoint, _merchant_address = found
        balance = await _balance_of(session, endpoint.merchant_id, public_key)
    except SQLAlchemyError:
        logger.exception("prepaid balance lookup failed")
        return _store_unavailable()
    return JSONResponse(
        content=_balance_read(endpoint.merchant_id, address, balance, totals=signed).model_dump(mode="json"),
        headers={"Cache-Control": "no-store", "Vary": f"{HEADER_BALANCE_TIMESTAMP}, {HEADER_BALANCE_SIGNATURE}"},
    )


# ---------------------------------------------------------------- merchant ledger


@router.get("/balances", response_model=list[PrepaidBalanceRead])
async def list_balances(
    merchant: CurrentMerchant,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[PrepaidBalanceRead]:
    rows = (
        await session.execute(
            select(PrepaidBalance)
            .where(PrepaidBalance.merchant_id == merchant.id)
            .order_by(PrepaidBalance.updated_at.desc(), PrepaidBalance.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return [_balance_read(merchant.id, row.payer_address, row) for row in rows]


@router.get("/deposits", response_model=list[PrepaidDepositRead])
async def list_deposits(
    merchant: CurrentMerchant,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[PrepaidDepositRead]:
    rows = (
        await session.execute(
            select(PrepaidDeposit)
            .where(PrepaidDeposit.merchant_id == merchant.id)
            .order_by(PrepaidDeposit.created_at.desc(), PrepaidDeposit.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return [PrepaidDepositRead.model_validate(row) for row in rows]


@router.get("/debits", response_model=list[PrepaidDebitRead])
async def list_debits(
    merchant: CurrentMerchant,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[PrepaidDebitRead]:
    rows = (
        await session.execute(
            select(PrepaidDebit)
            .where(PrepaidDebit.merchant_id == merchant.id)
            .order_by(PrepaidDebit.created_at.desc(), PrepaidDebit.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return [PrepaidDebitRead.model_validate(row) for row in rows]
