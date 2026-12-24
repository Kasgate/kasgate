"""Real-time Kaspa L1 address webhooks: merchant API, KAS billing (402 or prepaid), signed delivery, and watcher."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.deps import PaymentVerifier, get_db_session, get_engine, get_redis
from app.fees import FEE_VERSION_V2, X402_FEE_BPS_V2
from app.kaspa_types import payer_public_key, validate_kaspa_address
from app.merchant_showcase import validate_public_https_url
from app.models import (
    L1_WEBHOOK_BILLING_MODES,
    L1_WEBHOOK_EVENTS,
    L1_WEBHOOK_TEST_EVENT,
    LEDGER_KIND_L1_WEBHOOK_DEBIT,
    L1WebhookDelivery,
    L1WebhookSubscription,
    Merchant,
    PrepaidBalance,
    PrepaidDebit,
    PrepaidLedgerEntry,
    Settlement,
)
from app.payments import PaymentVerificationError, RpcUnavailableError
from app.schemas import (
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    WEBHOOK_DELIVERY_ID_HEADER,
    WEBHOOK_NETWORK_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    PaymentRequired,
    PaymentRequiredExtra,
    PaymentSignature,
    PlatformFee,
    PrepaidDebitHeader,
    compute_fee_split,
    new_payment_nonce,
    prepaid_body_hash,
)
from app.security import (
    RateLimit,
    enforce_rate_limit,
    get_current_merchant,
)
from app.webhooks import (
    MAX_WEBHOOK_RESPONSE_BYTES,
    USER_AGENT,
    AttemptResult,
    backoff_seconds,
    canonical_body,
    decrypt_secret,
    encrypt_secret,
    generate_webhook_secret,
    get_webhook_client,
    signature_header,
)

logger = logging.getLogger("kasgate.l1_webhooks")

router = APIRouter(prefix="/api/l1-webhooks", tags=["l1-webhooks"])

L1_EVENT_HEADER: Final = "X-KasGate-Event"
L1_CHALLENGE_PREFIX: Final = "kasgate:l1wh:challenge:"
L1_TX_USED_PREFIX: Final = "kasgate:l1wh:tx:"
L1_NONCE_USED_PREFIX: Final = "kasgate:l1wh:nonce:"
L1_REPLAY_TTL_SECONDS: Final = 30 * 86_400
MAX_ERROR_CHARS: Final = 300

RATE_LIMIT_L1_WEBHOOK_WRITE = RateLimit(
    route="l1_webhook_write",
    limit_setting="rl_l1_webhook_write_per_minute",
    window_seconds=60,
)
RATE_LIMIT_L1_WEBHOOK_TEST = RateLimit(
    route="l1_webhook_test",
    limit_setting="rl_l1_webhook_test_per_minute",
    window_seconds=60,
)

CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
RedisDep = Annotated[Redis, Depends(get_redis)]
EngineDep = Annotated[PaymentVerifier, Depends(get_engine)]


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _clip_error(message: str | None) -> str | None:
    if message is None:
        return None
    return message[:MAX_ERROR_CHARS]


def _serialize_event(event: Any) -> dict[str, Any]:
    if isinstance(event, dict):
        return dict(event)
    if hasattr(event, "model_dump"):
        dumped = event.model_dump(mode="json")
        if isinstance(dumped, dict):
            return dumped
    if dataclasses.is_dataclass(event) and not isinstance(event, type):
        return dataclasses.asdict(event)
    raise TypeError(f"unsupported L1 watch event type: {type(event).__name__}")


def _validate_events_list(events: Sequence[str]) -> list[str]:
    if not events:
        raise ValueError("events must include at least one event type")
    seen: list[str] = []
    for item in events:
        clean = item.strip()
        if clean not in L1_WEBHOOK_EVENTS:
            allowed = ", ".join(L1_WEBHOOK_EVENTS)
            raise ValueError(f"invalid event type '{clean}'; expected one of: {allowed}")
        if clean not in seen:
            seen.append(clean)
    return seen


# ---------------------------------------------------------------- schemas


class L1WebhookLimitsRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_active: int
    create_fee_sompi: int
    window_days: int
    deliveries_quota: int


class L1WebhookSubscriptionRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    address: str
    target_url: str
    events: list[str]
    min_confirmations: int
    status: str
    billing_mode: str
    paid_until: str | None
    deliveries_used: int
    deliveries_quota: int
    consecutive_failures: int
    last_polled_at: str | None
    created_at: str | None
    updated_at: str | None


class L1WebhookSubscriptionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subscriptions: list[L1WebhookSubscriptionRead]
    limits: L1WebhookLimitsRead


class L1WebhookSubscriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str = Field(min_length=10, max_length=128)
    target_url: str = Field(min_length=8, max_length=500)
    events: list[str] = Field(min_length=1, max_length=10)
    min_confirmations: int = Field(default=10, ge=1, le=1000)
    billing_mode: Literal["prepaid", "402"] | None = None

    @field_validator("target_url")
    @classmethod
    def _check_target_url(cls, v: str) -> str:
        return validate_public_https_url(v.strip(), "target_url")

    @field_validator("events")
    @classmethod
    def _check_events(cls, v: list[str]) -> list[str]:
        return _validate_events_list(v)


class L1WebhookSubscriptionCreated(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subscription: L1WebhookSubscriptionRead
    signing_secret: str


class L1WebhookSubscriptionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "paused"] | None = None
    target_url: str | None = Field(default=None, min_length=8, max_length=500)
    events: list[str] | None = Field(default=None, min_length=1, max_length=10)
    min_confirmations: int | None = Field(default=None, ge=1, le=1000)

    @field_validator("target_url")
    @classmethod
    def _check_target_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_public_https_url(v.strip(), "target_url")

    @field_validator("events")
    @classmethod
    def _check_events(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return _validate_events_list(v)


class L1WebhookDeliveryRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    subscription_id: str
    event_id: str
    event_type: str
    status: str
    attempts: int
    next_attempt_at: str | None
    last_http_status: int | None
    last_error: str | None
    delivered_at: str | None
    created_at: str | None


class L1WebhookDeliveryListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deliveries: list[L1WebhookDeliveryRead]


class L1WebhookTestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delivery: L1WebhookDeliveryRead


def _subscription_read(sub: L1WebhookSubscription) -> L1WebhookSubscriptionRead:
    return L1WebhookSubscriptionRead(
        id=str(sub.id),
        address=sub.address,
        target_url=sub.target_url,
        events=list(sub.events),
        min_confirmations=sub.min_confirmations,
        status=sub.status,
        billing_mode=sub.billing_mode,
        paid_until=_iso(sub.paid_until),
        deliveries_used=sub.deliveries_used,
        deliveries_quota=sub.deliveries_quota,
        consecutive_failures=sub.consecutive_failures,
        last_polled_at=_iso(sub.last_polled_at),
        created_at=_iso(sub.created_at),
        updated_at=_iso(sub.updated_at),
    )


def _delivery_read(delivery: L1WebhookDelivery) -> L1WebhookDeliveryRead:
    return L1WebhookDeliveryRead(
        id=str(delivery.id),
        subscription_id=str(delivery.subscription_id),
        event_id=delivery.event_id,
        event_type=delivery.event_type,
        status=delivery.status,
        attempts=delivery.attempts,
        next_attempt_at=_iso(delivery.next_attempt_at),
        last_http_status=delivery.last_http_status,
        last_error=delivery.last_error,
        delivered_at=_iso(delivery.delivered_at),
        created_at=_iso(delivery.created_at),
    )


def _limits_read(settings: Settings) -> L1WebhookLimitsRead:
    return L1WebhookLimitsRead(
        max_active=settings.l1_webhook_max_active_per_merchant,
        create_fee_sompi=settings.l1_webhook_create_fee_sompi,
        window_days=settings.l1_webhook_window_days,
        deliveries_quota=settings.l1_webhook_deliveries_quota,
    )


# ---------------------------------------------------------------- inspector bridge


async def _fetch_watch_utxos(engine: Any, address: str, network: str) -> tuple[Sequence[Any], int | None]:
    """Newest outpoints of `address` (up to the default 2000 window) plus the virtual DAA score, for the diff."""
    from app.kaspa_l1_inspector import fetch_address_utxos_for_watch

    items, virtual_daa = await fetch_address_utxos_for_watch(address, engine=engine, network=network)
    return items, virtual_daa


def _diff_utxo_snapshot(
    prev_snapshot: Mapping[str, Any],
    current_utxos: Sequence[Any],
    virtual_daa_score: int | None,
    *,
    min_confirmations: int = 10,
) -> tuple[dict[str, Any], list[Any]]:
    from app.kaspa_l1_inspector import diff_address_utxo_snapshot

    return diff_address_utxo_snapshot(
        dict(prev_snapshot),
        list(current_utxos),
        virtual_daa_score,
        min_confirmations=min_confirmations,
    )


async def _seed_initial_snapshot(engine: Any, address: str, network: str, min_confirmations: int) -> dict[str, Any]:
    """Best-effort initial UTXO snapshot so historical outputs do not fire synthetic incoming events."""
    try:
        utxos, virtual_daa = await _fetch_watch_utxos(engine, address, network)
        snapshot, _events = _diff_utxo_snapshot({}, utxos, virtual_daa, min_confirmations=min_confirmations)
        return dict(snapshot)
    except Exception as exc:
        logger.warning("l1 webhook initial snapshot seeding failed for %s: %s", address, exc)
        return {}


# ---------------------------------------------------------------- billing helpers


def _build_402_challenge(settings: Settings) -> PaymentRequired:
    fee = settings.l1_webhook_create_fee_sompi
    split = compute_fee_split(fee, fee_bps=X402_FEE_BPS_V2)
    nonce = new_payment_nonce()
    expires_at = _now().replace(microsecond=0) + timedelta(seconds=settings.payment_max_age_seconds)
    return PaymentRequired(
        network=settings.kaspa_network,
        amount=str(fee),
        payTo=settings.kasgate_treasury_address,
        platformFee=PlatformFee(
            feeTo=settings.kasgate_treasury_address,
            feeAmount=str(split.fee_sompi),
        ),
        nonce=nonce,
        expiresAt=expires_at,
        extra=PaymentRequiredExtra(feeVersion=FEE_VERSION_V2, feeBps=X402_FEE_BPS_V2),
    )


async def _issue_402_response(
    redis: Redis,
    settings: Settings,
    *,
    code: str = "payment_required",
    detail: str = "KAS payment is required to create an L1 webhook subscription.",
) -> JSONResponse:
    required = _build_402_challenge(settings)
    try:
        await redis.set(
            f"{L1_CHALLENGE_PREFIX}{required.nonce}",
            required.model_dump_json(),
            ex=settings.payment_max_age_seconds,
        )
    except RedisError as exc:
        logger.exception("failed to persist L1 webhook 402 challenge")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment challenge store is temporarily unavailable.",
        ) from exc
    return JSONResponse(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        content={
            "code": code,
            "detail": detail,
            "required": required.model_dump(mode="json"),
        },
        headers={
            HEADER_PAYMENT_REQUIRED: required.to_header(),
            "Cache-Control": "no-store",
        },
    )


L1_PREPAID_SLUG: Final = "__l1_webhooks__"
L1_PREPAID_PATH: Final = "/api/l1-webhooks/subscriptions"
L1_PREPAID_CHALLENGE_PATH: Final = "/api/l1-webhooks/subscriptions/prepaid-challenge"


def _json_error(status_code: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, "detail": detail})


def _replayed_response() -> JSONResponse:
    return _json_error(
        status.HTTP_409_CONFLICT,
        "payment_replayed",
        "This transaction or payment nonce was already used.",
    )


def l1_prepaid_merchant_ids(settings: Settings, merchant_id: uuid.UUID) -> frozenset[uuid.UUID]:
    """Merchants whose prepaid balances may pay for L1 webhook subscriptions.

    The platform merchants are the admin flagged ones (UPSTREAM_ADMIN_MERCHANT_IDS). When none is configured,
    a merchant may only spend prepaid credit held with itself, never credit held with another merchant.
    """
    platform = frozenset(settings.upstream_admin_merchant_ids)
    return platform if platform else frozenset({merchant_id})


def l1_prepaid_issuing_merchant_id(settings: Settings, merchant_id: uuid.UUID) -> uuid.UUID:
    platform = sorted(settings.upstream_admin_merchant_ids, key=str)
    return platform[0] if platform else merchant_id


@dataclasses.dataclass(frozen=True)
class PrepaidDebitAuthorization:
    nonce: str
    challenge_key: str
    lock_key: str
    balance_merchant_id: uuid.UUID
    payer_public_key: str
    payer_address: str


async def _authorize_prepaid_debit(
    redis: Redis,
    session: AsyncSession,
    settings: Settings,
    merchant: Merchant,
    request: Request,
    prepaid_header: str,
    fee_sompi: int,
    body: bytes,
) -> PrepaidDebitAuthorization | JSONResponse:
    """Verify a signed, route bound X-KasGate-Prepaid header. Never debits; never accepts an unsigned header."""
    from app.proxy import (
        StoredPrepaidChallenge,
        prepaid_challenge_key,
        prepaid_nonce_lock_key,
        request_path_and_query,
        verify_prepaid_signature,
    )

    try:
        debit_hdr = PrepaidDebitHeader.from_header(prepaid_header.strip())
    except (ValidationError, ValueError):
        return _json_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_prepaid_header",
            f"{HEADER_PREPAID_DEBIT} must be a signed prepaid debit header.",
        )
    nonce = debit_hdr.nonce
    challenge_key = prepaid_challenge_key(nonce)
    try:
        stored_raw = await redis.get(challenge_key)
    except RedisError as exc:
        logger.exception("prepaid challenge store unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Prepaid debit store is temporarily unavailable.",
        ) from exc
    if stored_raw is None:
        return _json_error(
            status.HTTP_402_PAYMENT_REQUIRED,
            "prepaid_challenge_expired",
            "The prepaid challenge is unknown, expired or already used; request a new one.",
        )
    try:
        stored = StoredPrepaidChallenge.from_json(stored_raw)
    except (ValidationError, ValueError, KeyError, TypeError):
        return _json_error(
            status.HTTP_402_PAYMENT_REQUIRED, "invalid_prepaid_header", "The prepaid challenge is malformed."
        )

    if stored.expires_at <= _now():
        return _json_error(
            status.HTTP_402_PAYMENT_REQUIRED,
            "prepaid_challenge_expired",
            "The prepaid challenge has expired; request a new one.",
        )
    if (
        stored.slug != L1_PREPAID_SLUG
        or stored.method != "POST"
        or stored.path != request_path_and_query(request)
        or stored.path.split("?", 1)[0] != L1_PREPAID_PATH
        or stored.body_hash != prepaid_body_hash(body)
        or stored.merchant_id not in l1_prepaid_merchant_ids(settings, merchant.id)
    ):
        return _json_error(
            status.HTTP_402_PAYMENT_REQUIRED,
            "invalid_prepaid_header",
            "The prepaid challenge was issued for another route, body or merchant.",
        )
    if stored.amount_sompi != fee_sompi:
        return _json_error(
            status.HTTP_402_PAYMENT_REQUIRED,
            "invalid_prepaid_header",
            "The prepaid challenge amount does not match the L1 webhook subscription fee.",
        )
    if payer_public_key(stored.payer_address) != stored.payer_public_key or not verify_prepaid_signature(
        stored.message(nonce), debit_hdr.signature, stored.payer_public_key
    ):
        return _json_error(
            status.HTTP_402_PAYMENT_REQUIRED,
            "invalid_prepaid_signature",
            "Signature is not a signature by the depositing key over this debit challenge.",
        )

    used_sub = (
        await session.execute(select(L1WebhookSubscription.id).where(L1WebhookSubscription.payment_nonce == nonce))
    ).first()
    used_debit = (await session.execute(select(PrepaidDebit.id).where(PrepaidDebit.nonce == nonce))).first()
    if used_sub is not None or used_debit is not None:
        return _json_error(
            status.HTTP_409_CONFLICT, "prepaid_nonce_replayed", "This prepaid debit nonce was already used."
        )

    lock_key = prepaid_nonce_lock_key(nonce)
    try:
        claimed = bool(await redis.set(lock_key, "1", nx=True, ex=L1_REPLAY_TTL_SECONDS))
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Prepaid replay protection is temporarily unavailable.",
        ) from exc
    if not claimed:
        return _json_error(
            status.HTTP_409_CONFLICT, "prepaid_nonce_replayed", "This prepaid debit is already being processed."
        )
    return PrepaidDebitAuthorization(
        nonce=nonce,
        challenge_key=challenge_key,
        lock_key=lock_key,
        balance_merchant_id=stored.merchant_id,
        payer_public_key=stored.payer_public_key,
        payer_address=stored.payer_address,
    )


async def _debit_prepaid_balance(
    session: AsyncSession,
    auth: PrepaidDebitAuthorization,
    subscription_id: uuid.UUID,
    fee_sompi: int,
) -> tuple[bool, str | None]:
    """Debit the signed payer's balance held with the challenge merchant and write the ledger row.

    Runs inside the caller's transaction, which also inserts the subscription; nothing is committed here.
    """
    now = _now()
    spendable = (
        PrepaidBalance.merchant_id == auth.balance_merchant_id,
        PrepaidBalance.payer_public_key == auth.payer_public_key,
        PrepaidBalance.balance_sompi - PrepaidBalance.refund_hold_sompi >= fee_sompi,
        or_(PrepaidBalance.expires_at.is_(None), PrepaidBalance.expires_at > now),
    )
    from_credit = func.least(PrepaidBalance.credit_balance_sompi, fee_sompi)
    row = (
        await session.execute(
            update(PrepaidBalance)
            .where(*spendable)
            .values(
                balance_sompi=PrepaidBalance.balance_sompi - fee_sompi,
                debited_sompi=PrepaidBalance.debited_sompi + fee_sompi,
                credit_balance_sompi=PrepaidBalance.credit_balance_sompi - from_credit,
                updated_at=func.now(),
            )
            .returning(PrepaidBalance.id, PrepaidBalance.balance_sompi)
        )
    ).one_or_none()
    if row is None:
        return False, "insufficient_balance"
    balance_id, balance_after = row
    session.add(
        PrepaidLedgerEntry(
            balance_id=balance_id,
            merchant_id=auth.balance_merchant_id,
            payer_address=auth.payer_address,
            kind=LEDGER_KIND_L1_WEBHOOK_DEBIT,
            direction="debit",
            amount_sompi=fee_sompi,
            balance_after_sompi=int(balance_after),
            note=f"l1 webhook subscription {subscription_id} prepaid nonce {auth.nonce}"[:300],
        )
    )
    await session.flush()
    return True, None


@dataclasses.dataclass(frozen=True)
class Verified402Payment:
    tx_id: str
    nonce: str
    challenge_key: str
    lock_keys: tuple[str, ...]


async def _release_keys(redis: Redis, keys: Sequence[str]) -> None:
    if not keys:
        return
    with contextlib.suppress(RedisError):
        await redis.delete(*keys)


async def _payment_seen_before(session: AsyncSession, tx_ids: Sequence[str], nonce: str) -> bool:
    """Durable replay check across L1 webhook subscriptions, proxy settlements and prepaid debits."""
    ids = [t for t in tx_ids if t]
    sub = (
        await session.execute(
            select(L1WebhookSubscription.id).where(
                or_(
                    L1WebhookSubscription.payment_tx_id.in_(ids),
                    L1WebhookSubscription.payment_nonce == nonce,
                )
            )
        )
    ).first()
    if sub is not None:
        return True
    settled = (
        await session.execute(
            select(Settlement.id).where(or_(Settlement.tx_id.in_(ids), Settlement.payment_nonce == nonce))
        )
    ).first()
    if settled is not None:
        return True
    debit = (await session.execute(select(PrepaidDebit.id).where(PrepaidDebit.nonce == nonce))).first()
    return debit is not None


async def _verify_402_payment(
    redis: Redis,
    session: AsyncSession,
    engine: PaymentVerifier,
    settings: Settings,
    sig_header: str,
) -> Verified402Payment | JSONResponse:
    """Verify PAYMENT-SIGNATURE first, then claim replay locks. Returns the verified payment on success."""
    from app.proxy import REPLAY_LOCK_PREFIX

    try:
        signature = PaymentSignature.from_header(sig_header)
    except (ValidationError, ValueError):
        return await _issue_402_response(
            redis,
            settings,
            code="invalid_payment_header",
            detail="PAYMENT-SIGNATURE header is malformed or invalid.",
        )

    challenge_key = f"{L1_CHALLENGE_PREFIX}{signature.nonce}"
    try:
        challenge_raw = await redis.get(challenge_key)
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment challenge store is temporarily unavailable.",
        ) from exc
    if challenge_raw is None:
        # The challenge may be gone because this payment already succeeded: answer replays durably.
        if await _payment_seen_before(session, [signature.txId], signature.nonce):
            return _replayed_response()
        return await _issue_402_response(
            redis,
            settings,
            code="payment_expired",
            detail="The payment challenge is unknown or has expired; pay the fresh challenge.",
        )
    try:
        required = PaymentRequired.model_validate_json(challenge_raw)
    except ValidationError:
        return await _issue_402_response(
            redis,
            settings,
            code="payment_expired",
            detail="The payment challenge is unknown or has expired; pay the fresh challenge.",
        )

    # Verify (and settle) before claiming anything, so an invalid payment can never burn a tx id or nonce.
    try:
        verified, tx = engine.verify(signature, required)
        await engine.resolve_inputs(signature, tx)
        verified = await engine.settle(tx, verified, required)
    except RpcUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Kaspa node unavailable during payment verification: {exc.message}",
        ) from exc
    except PaymentVerificationError as exc:
        return await _issue_402_response(redis, settings, code=exc.code, detail=exc.message)

    tx_ids = sorted({signature.txId.lower(), verified.tx_id.lower()})
    if await _payment_seen_before(session, tx_ids, signature.nonce):
        return _replayed_response()

    # Shared tx namespace with the proxy (kasgate:tx:), so one L1 tx cannot pay a /p/{slug} call and a subscription.
    lock_keys = [f"{REPLAY_LOCK_PREFIX}{t}" for t in tx_ids]
    lock_keys += [f"{L1_TX_USED_PREFIX}{t}" for t in tx_ids]
    lock_keys.append(f"{L1_NONCE_USED_PREFIX}{signature.nonce}")
    claimed: list[str] = []
    try:
        for key in lock_keys:
            if not await redis.set(key, "1", nx=True, ex=L1_REPLAY_TTL_SECONDS):
                await _release_keys(redis, claimed)
                return _replayed_response()
            claimed.append(key)
    except RedisError as exc:
        await _release_keys(redis, claimed)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment replay protection is temporarily unavailable.",
        ) from exc
    return Verified402Payment(
        tx_id=verified.tx_id.lower(),
        nonce=signature.nonce,
        challenge_key=challenge_key,
        lock_keys=tuple(claimed),
    )


async def _lock_merchant_and_count_active(session: AsyncSession, merchant_id: uuid.UUID) -> int:
    """Serialize subscription cap decisions per merchant by locking the merchant row, then count active ones."""
    await session.execute(select(Merchant.id).where(Merchant.id == merchant_id).with_for_update())
    return int(
        (
            await session.execute(
                select(func.count(L1WebhookSubscription.id)).where(
                    L1WebhookSubscription.merchant_id == merchant_id,
                    L1WebhookSubscription.status == "active",
                )
            )
        ).scalar_one()
    )


def _cap_reached_error(settings: Settings) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            f"Active L1 webhook subscription cap reached "
            f"({settings.l1_webhook_max_active_per_merchant} maximum per merchant)."
        ),
    )


# ---------------------------------------------------------------- signed delivery


async def send_l1_webhook(
    client: httpx.AsyncClient,
    *,
    url: str,
    secret: str,
    delivery_id: uuid.UUID,
    event_type: str,
    body: bytes,
    timeout_seconds: float,
    network: str,
    timestamp: int | None = None,
) -> AttemptResult:
    """POST one HMAC-signed L1 webhook delivery. Never raises, never follows redirects, bounds response read."""
    stamp = int(time.time()) if timestamp is None else timestamp
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        WEBHOOK_SIGNATURE_HEADER: signature_header(secret, stamp, body),
        L1_EVENT_HEADER: event_type,
        WEBHOOK_DELIVERY_ID_HEADER: str(delivery_id),
        WEBHOOK_NETWORK_HEADER: network,
    }
    try:
        async with asyncio.timeout(timeout_seconds):
            req = client.build_request("POST", url, headers=headers, content=body)
            response = await client.send(req, stream=True, follow_redirects=False)
            try:
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_WEBHOOK_RESPONSE_BYTES:
                        break
            finally:
                await response.aclose()
    except TimeoutError:
        return AttemptResult(ok=False, status_code=None, error=f"timed out after {timeout_seconds:g}s")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return AttemptResult(ok=False, status_code=None, error=_clip_error(f"{type(exc).__name__}: {exc}"))
    code = response.status_code
    if 200 <= code < 300:
        return AttemptResult(ok=True, status_code=code, error=None)
    if 300 <= code < 400:
        return AttemptResult(ok=False, status_code=code, error="redirects are not followed; use the final URL")
    return AttemptResult(ok=False, status_code=code, error=f"receiver answered HTTP {code}")


# ---------------------------------------------------------------- ownership helper


async def _owned_subscription(session: AsyncSession, merchant: Merchant, sub_id: uuid.UUID) -> L1WebhookSubscription:
    sub = (
        await session.execute(
            select(L1WebhookSubscription).where(
                L1WebhookSubscription.id == sub_id,
                L1WebhookSubscription.merchant_id == merchant.id,
            )
        )
    ).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="L1 webhook subscription not found.")
    return sub


# ---------------------------------------------------------------- merchant routes


@router.get("/subscriptions", response_model=L1WebhookSubscriptionListResponse)
async def list_subscriptions(
    merchant: CurrentMerchant,
    session: DbSession,
) -> L1WebhookSubscriptionListResponse:
    settings = get_settings()
    rows = (
        (
            await session.execute(
                select(L1WebhookSubscription)
                .where(L1WebhookSubscription.merchant_id == merchant.id)
                .order_by(L1WebhookSubscription.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return L1WebhookSubscriptionListResponse(
        subscriptions=[_subscription_read(row) for row in rows],
        limits=_limits_read(settings),
    )


class L1WebhookPrepaidChallengeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payer_address: str = Field(min_length=10, max_length=128)
    body_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class L1WebhookPrepaidChallenge(BaseModel):
    nonce: str
    message: str
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    method: str
    path: str
    body_hash: str
    amount_sompi: str
    expires_at: datetime
    header: str


@router.post("/subscriptions/prepaid-challenge", status_code=status.HTTP_201_CREATED)
async def issue_subscription_prepaid_challenge(
    payload: L1WebhookPrepaidChallengeRequest,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
) -> L1WebhookPrepaidChallenge:
    """Issue a single use prepaid debit challenge bound to POST /api/l1-webhooks/subscriptions and the exact body."""
    from app.proxy import StoredPrepaidChallenge, prepaid_challenge_key

    settings = get_settings()
    await enforce_rate_limit(redis, RATE_LIMIT_L1_WEBHOOK_WRITE, f"merchant:{merchant.id}")
    public_key = payer_public_key(payload.payer_address)
    if public_key is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="payer_address must be a Kaspa P2PK address on the gateway network.",
        )
    try:
        validate_kaspa_address(payload.payer_address, settings.kaspa_network)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    balance_merchant_id = l1_prepaid_issuing_merchant_id(settings, merchant.id)
    fee = settings.l1_webhook_create_fee_sompi
    balance = (
        await session.execute(
            select(PrepaidBalance).where(
                PrepaidBalance.merchant_id == balance_merchant_id,
                PrepaidBalance.payer_public_key == public_key,
            )
        )
    ).scalar_one_or_none()
    spendable = 0
    if balance is not None and (balance.expires_at is None or balance.expires_at > _now()):
        spendable = balance.balance_sompi - balance.refund_hold_sompi
    if spendable < fee:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"Spendable prepaid KAS balance is insufficient for L1 webhook creation ({fee} sompi required).",
        )

    nonce = new_payment_nonce()
    stored = StoredPrepaidChallenge(
        slug=L1_PREPAID_SLUG,
        merchant_id=balance_merchant_id,
        payer_address=payload.payer_address,
        payer_public_key=public_key,
        method="POST",
        path=L1_PREPAID_PATH,
        body_hash=payload.body_hash,
        amount_sompi=fee,
        kas_usd_rate=None,
        expires_at=_now().replace(microsecond=0) + timedelta(seconds=settings.payment_max_age_seconds),
    )
    try:
        await redis.set(prepaid_challenge_key(nonce), stored.to_json(), ex=settings.payment_max_age_seconds)
    except RedisError as exc:
        logger.exception("prepaid challenge store unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Prepaid debit store is temporarily unavailable.",
        ) from exc
    return L1WebhookPrepaidChallenge(
        nonce=nonce,
        message=stored.message(nonce),
        slug=stored.slug,
        merchant_id=stored.merchant_id,
        payer_address=stored.payer_address,
        method=stored.method,
        path=stored.path,
        body_hash=stored.body_hash,
        amount_sompi=str(fee),
        expires_at=stored.expires_at,
        header=HEADER_PREPAID_DEBIT,
    )


@router.post(
    "/subscriptions",
    status_code=status.HTTP_201_CREATED,
    response_model=L1WebhookSubscriptionCreated,
)
async def create_subscription(
    request: Request,
    payload: L1WebhookSubscriptionCreate,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
    engine: EngineDep,
) -> Response:
    settings = get_settings()
    await enforce_rate_limit(redis, RATE_LIMIT_L1_WEBHOOK_WRITE, f"merchant:{merchant.id}")

    try:
        validated_address = validate_kaspa_address(payload.address, settings.kaspa_network)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    prepaid_header = request.headers.get(HEADER_PREPAID_DEBIT)
    sig_header = request.headers.get(HEADER_PAYMENT_SIGNATURE)
    if prepaid_header and sig_header:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Send either {HEADER_PREPAID_DEBIT} or {HEADER_PAYMENT_SIGNATURE}, not both.",
        )

    billing_mode: str = payload.billing_mode or ("prepaid" if prepaid_header is not None else "402")
    if billing_mode not in L1_WEBHOOK_BILLING_MODES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid billing_mode.")

    fee = settings.l1_webhook_create_fee_sompi
    prepaid_auth: PrepaidDebitAuthorization | None = None
    paid_402: Verified402Payment | None = None

    if billing_mode == "prepaid" or prepaid_header is not None:
        billing_mode = "prepaid"
        if not prepaid_header:
            return JSONResponse(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                content={
                    "code": "prepaid_signature_required",
                    "detail": (
                        f"Prepaid billing needs a signed {HEADER_PREPAID_DEBIT} header. Request a challenge at "
                        f"POST {L1_PREPAID_CHALLENGE_PATH} with the SHA-256 body hash of this request."
                    ),
                    "prepaid_challenge_url": L1_PREPAID_CHALLENGE_PATH,
                },
            )
        raw_body = await request.body()
        authorized = await _authorize_prepaid_debit(
            redis, session, settings, merchant, request, prepaid_header, fee, raw_body
        )
        if isinstance(authorized, JSONResponse):
            return authorized
        prepaid_auth = authorized
    else:
        if not sig_header:
            return await _issue_402_response(redis, settings)
        verified = await _verify_402_payment(redis, session, engine, settings, sig_header)
        if isinstance(verified, JSONResponse):
            return verified
        paid_402 = verified

    claimed_keys: list[str] = list(paid_402.lock_keys) if paid_402 is not None else []
    if prepaid_auth is not None:
        claimed_keys.append(prepaid_auth.lock_key)

    async def _abort() -> None:
        await session.rollback()
        await _release_keys(redis, claimed_keys)

    # Cap check under the merchant row lock, inside the transaction that inserts the subscription.
    try:
        active_count = await _lock_merchant_and_count_active(session, merchant.id)
    except SQLAlchemyError as exc:
        await _abort()
        logger.exception("merchant lock failed for L1 webhook create")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Subscription store is temporarily unavailable."
        ) from exc
    if active_count >= settings.l1_webhook_max_active_per_merchant:
        await _abort()
        raise _cap_reached_error(settings)

    initial_snapshot = await _seed_initial_snapshot(
        engine, validated_address, settings.kaspa_network, payload.min_confirmations
    )
    plaintext_secret = generate_webhook_secret()
    now = _now()
    sub_id = uuid.uuid4()

    if prepaid_auth is not None:
        try:
            ok, _err = await _debit_prepaid_balance(session, prepaid_auth, sub_id, fee)
        except IntegrityError:
            await _abort()
            return _json_error(
                status.HTTP_409_CONFLICT, "prepaid_nonce_replayed", "This prepaid debit nonce was already used."
            )
        except SQLAlchemyError as exc:
            await _abort()
            logger.exception("prepaid debit failed for L1 webhook create")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Prepaid debit store is temporarily unavailable.",
            ) from exc
        if not ok:
            await _abort()
            return JSONResponse(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                content={
                    "code": "insufficient_balance",
                    "detail": (
                        f"Spendable prepaid KAS balance is insufficient for L1 webhook creation ({fee} sompi required)."
                    ),
                },
            )

    sub = L1WebhookSubscription(
        id=sub_id,
        merchant_id=merchant.id,
        address=validated_address,
        target_url=payload.target_url,
        secret_ciphertext=encrypt_secret(plaintext_secret),
        events=list(payload.events),
        min_confirmations=payload.min_confirmations,
        status="active",
        last_utxo_snapshot=initial_snapshot,
        last_polled_at=now if initial_snapshot else None,
        consecutive_failures=0,
        billing_mode=billing_mode,
        paid_until=now + timedelta(days=settings.l1_webhook_window_days),
        deliveries_used=0,
        deliveries_quota=settings.l1_webhook_deliveries_quota,
        payment_tx_id=paid_402.tx_id if paid_402 is not None else None,
        payment_nonce=paid_402.nonce if paid_402 is not None else (prepaid_auth.nonce if prepaid_auth else None),
    )
    session.add(sub)
    # One atomic commit: subscription, durable payment tx id and nonce, prepaid debit and ledger row.
    try:
        await session.commit()
    except IntegrityError:
        await _abort()
        return _replayed_response()
    except SQLAlchemyError as exc:
        await _abort()
        logger.exception("L1 webhook subscription could not be stored")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Subscription store is temporarily unavailable."
        ) from exc

    if paid_402 is not None:
        with contextlib.suppress(RedisError):
            await redis.delete(paid_402.challenge_key)
    if prepaid_auth is not None:
        with contextlib.suppress(RedisError):
            await redis.delete(prepaid_auth.challenge_key)
    await session.refresh(sub)

    result = L1WebhookSubscriptionCreated(
        subscription=_subscription_read(sub),
        signing_secret=plaintext_secret,
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=result.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.patch("/subscriptions/{sub_id}", response_model=L1WebhookSubscriptionRead)
async def update_subscription(
    sub_id: uuid.UUID,
    payload: L1WebhookSubscriptionUpdate,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
) -> L1WebhookSubscriptionRead:
    settings = get_settings()
    await enforce_rate_limit(redis, RATE_LIMIT_L1_WEBHOOK_WRITE, f"merchant:{merchant.id}")
    sub = await _owned_subscription(session, merchant, sub_id)

    if payload.status is not None and payload.status != sub.status:
        if payload.status == "active":
            now = _now()
            if sub.paid_until is not None and sub.paid_until <= now:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Subscription billing window has expired.",
                )
            if sub.deliveries_used >= sub.deliveries_quota:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Subscription delivery quota has been exhausted.",
                )
            # Lock the merchant row before counting so concurrent reactivations cannot exceed the cap.
            active_count = await _lock_merchant_and_count_active(session, merchant.id)
            await session.refresh(sub)
            if sub.status != "active" and active_count >= settings.l1_webhook_max_active_per_merchant:
                await session.rollback()
                raise _cap_reached_error(settings)
            sub.consecutive_failures = 0
        sub.status = payload.status

    if payload.target_url is not None:
        sub.target_url = payload.target_url
    if payload.events is not None:
        sub.events = list(payload.events)
    if payload.min_confirmations is not None:
        sub.min_confirmations = payload.min_confirmations

    await session.commit()
    await session.refresh(sub)
    return _subscription_read(sub)


@router.delete("/subscriptions/{sub_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subscription(
    sub_id: uuid.UUID,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
) -> Response:
    await enforce_rate_limit(redis, RATE_LIMIT_L1_WEBHOOK_WRITE, f"merchant:{merchant.id}")
    sub = await _owned_subscription(session, merchant, sub_id)
    await session.delete(sub)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/subscriptions/{sub_id}/deliveries", response_model=L1WebhookDeliveryListResponse)
async def list_subscription_deliveries(
    sub_id: uuid.UUID,
    merchant: CurrentMerchant,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> L1WebhookDeliveryListResponse:
    sub = await _owned_subscription(session, merchant, sub_id)
    rows = (
        (
            await session.execute(
                select(L1WebhookDelivery)
                .where(L1WebhookDelivery.subscription_id == sub.id)
                .order_by(L1WebhookDelivery.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return L1WebhookDeliveryListResponse(deliveries=[_delivery_read(row) for row in rows])


@router.post("/subscriptions/{sub_id}/test", response_model=L1WebhookTestResponse)
async def test_subscription(
    request: Request,
    sub_id: uuid.UUID,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
) -> L1WebhookTestResponse:
    settings = get_settings()
    await enforce_rate_limit(redis, RATE_LIMIT_L1_WEBHOOK_TEST, f"merchant:{merchant.id}")
    sub = await _owned_subscription(session, merchant, sub_id)

    now = _now()
    delivery_id = uuid.uuid4()
    event_id = f"l1test_{uuid.uuid4().hex}"
    envelope: dict[str, Any] = {
        "id": event_id,
        "type": L1_WEBHOOK_TEST_EVENT,
        "network": settings.kaspa_network,
        "livemode": settings.kaspa_network == "kaspa:mainnet",
        "created_at": _iso(now),
        "data": {
            "subscription_id": str(sub.id),
            "address": sub.address,
            "message": "Synthetic Kaspa L1 webhook test event.",
        },
    }
    body = canonical_body(envelope)
    secret = decrypt_secret(sub.secret_ciphertext)
    client = get_webhook_client(request)
    outcome = await send_l1_webhook(
        client,
        url=sub.target_url,
        secret=secret,
        delivery_id=delivery_id,
        event_type=L1_WEBHOOK_TEST_EVENT,
        body=body,
        timeout_seconds=settings.webhook_timeout_seconds,
        network=settings.kaspa_network,
    )

    delivery = L1WebhookDelivery(
        id=delivery_id,
        subscription_id=sub.id,
        event_id=event_id,
        event_type=L1_WEBHOOK_TEST_EVENT,
        payload_json=envelope,
        status="delivered" if outcome.ok else "failed",
        attempts=1,
        next_attempt_at=None,
        last_http_status=outcome.status_code,
        last_error=_clip_error(outcome.error),
        delivered_at=now if outcome.ok else None,
    )
    session.add(delivery)
    await session.commit()
    await session.refresh(delivery)
    return L1WebhookTestResponse(delivery=_delivery_read(delivery))


# ---------------------------------------------------------------- watcher


def _event_id_and_type(event_data: Mapping[str, Any], sub: L1WebhookSubscription) -> tuple[str, str]:
    event_type = str(event_data.get("event_type") or event_data.get("type") or "")
    raw_id = event_data.get("event_id") or event_data.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()[:160], event_type
    tx_id = str(event_data.get("tx_id") or "")
    index = str(
        event_data.get("output_index") if event_data.get("output_index") is not None else event_data.get("index", "0")
    )
    return f"{event_type}:{sub.address}:{tx_id}:{index}"[:160], event_type


async def poll_l1_subscriptions_once(
    maker: async_sessionmaker[AsyncSession],
    engine: Any,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """Poll active non-expired L1 webhook subscriptions, diff UTXOs, and enqueue idempotent deliveries."""
    current_time = now or _now()
    enqueued = 0
    async with maker() as session:
        subs = (
            (
                await session.execute(
                    select(L1WebhookSubscription)
                    .where(
                        L1WebhookSubscription.status == "active",
                        or_(
                            L1WebhookSubscription.paid_until.is_(None), L1WebhookSubscription.paid_until > current_time
                        ),
                        L1WebhookSubscription.deliveries_used < L1WebhookSubscription.deliveries_quota,
                    )
                    .order_by(L1WebhookSubscription.last_polled_at.asc().nullsfirst())
                    .limit(settings.l1_webhook_poll_batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not subs:
            return 0

        unique_addresses = list(dict.fromkeys(sub.address for sub in subs))
        fetched: dict[str, tuple[Sequence[Any], int | None]] = {}
        for addr in unique_addresses:
            try:
                fetched[addr] = await _fetch_watch_utxos(engine, addr, settings.kaspa_network)
            except Exception as exc:
                # Skip this address for this pass so an unavailable node never looks like spent UTXOs.
                logger.warning("l1 webhook watcher poll failed for %s: %s", addr, exc)

        hour_ago = current_time - timedelta(hours=1)
        for sub in subs:
            if sub.address not in fetched:
                continue
            addr_utxos, virtual_daa = fetched[sub.address]
            new_snapshot, raw_events = _diff_utxo_snapshot(
                sub.last_utxo_snapshot,
                addr_utxos,
                virtual_daa,
                min_confirmations=sub.min_confirmations,
            )
            sub.last_utxo_snapshot = dict(new_snapshot)
            sub.last_polled_at = current_time

            if not raw_events:
                continue

            recent_count = int(
                (
                    await session.execute(
                        select(func.count(L1WebhookDelivery.id)).where(
                            L1WebhookDelivery.subscription_id == sub.id,
                            L1WebhookDelivery.created_at >= hour_ago,
                        )
                    )
                ).scalar_one()
            )
            remaining_hourly = max(settings.l1_webhook_hourly_delivery_cap - recent_count, 0)
            remaining_quota = max(sub.deliveries_quota - sub.deliveries_used, 0)
            budget = min(remaining_hourly, remaining_quota)
            if budget <= 0:
                continue

            allowed_events = set(sub.events)
            for raw_event in raw_events:
                if budget <= 0:
                    break
                event_data = _serialize_event(raw_event)
                event_id, event_type = _event_id_and_type(event_data, sub)
                if event_type not in allowed_events:
                    continue
                envelope: dict[str, Any] = {
                    "id": event_id,
                    "type": event_type,
                    "network": settings.kaspa_network,
                    "livemode": settings.kaspa_network == "kaspa:mainnet",
                    "created_at": _iso(current_time),
                    "data": {
                        "subscription_id": str(sub.id),
                        "address": sub.address,
                        **event_data,
                    },
                }
                try:
                    async with session.begin_nested():
                        session.add(
                            L1WebhookDelivery(
                                id=uuid.uuid4(),
                                subscription_id=sub.id,
                                event_id=event_id,
                                event_type=event_type,
                                payload_json=envelope,
                                status="pending",
                                attempts=0,
                                next_attempt_at=current_time,
                            )
                        )
                        await session.flush()
                    enqueued += 1
                    budget -= 1
                except IntegrityError:
                    # Idempotent duplicate (subscription_id, event_id); already queued or delivered.
                    continue

        await session.commit()
    return enqueued


async def deliver_due_l1_webhooks(
    maker: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    now: datetime | None = None,
    jitter: float | None = None,
) -> int:
    """Deliver pending and due-retry L1 webhook deliveries, applying exponential backoff and auto-disable."""
    current_time = now or _now()
    processed = 0

    async with maker() as session:
        rows = (
            await session.execute(
                select(L1WebhookDelivery, L1WebhookSubscription)
                .join(L1WebhookSubscription, L1WebhookSubscription.id == L1WebhookDelivery.subscription_id)
                .where(
                    L1WebhookDelivery.status.in_(("pending", "failed")),
                    or_(
                        L1WebhookDelivery.next_attempt_at.is_(None),
                        L1WebhookDelivery.next_attempt_at <= current_time,
                    ),
                    L1WebhookSubscription.status == "active",
                )
                .order_by(L1WebhookDelivery.created_at.asc())
                .limit(settings.l1_webhook_poll_batch_size)
            )
        ).all()

        for delivery, sub in rows:
            if sub.status != "active":
                continue
            if sub.deliveries_used >= sub.deliveries_quota:
                delivery.status = "dead"
                delivery.next_attempt_at = None
                delivery.last_error = "delivery quota exhausted"
                processed += 1
                continue
            if sub.paid_until is not None and sub.paid_until <= current_time:
                delivery.status = "dead"
                delivery.next_attempt_at = None
                delivery.last_error = "subscription window expired"
                processed += 1
                continue

            secret = decrypt_secret(sub.secret_ciphertext)
            body = canonical_body(delivery.payload_json)
            delivery.attempts += 1
            outcome = await send_l1_webhook(
                client,
                url=sub.target_url,
                secret=secret,
                delivery_id=delivery.id,
                event_type=delivery.event_type,
                body=body,
                timeout_seconds=settings.webhook_timeout_seconds,
                network=settings.kaspa_network,
            )
            delivery.last_http_status = outcome.status_code
            delivery.last_error = _clip_error(outcome.error)

            if outcome.ok:
                delivery.status = "delivered"
                delivery.delivered_at = current_time
                delivery.next_attempt_at = None
                sub.consecutive_failures = 0
                sub.deliveries_used += 1
            elif delivery.attempts >= settings.l1_webhook_max_attempts:
                delivery.status = "dead"
                delivery.next_attempt_at = None
                sub.consecutive_failures += 1
                if sub.consecutive_failures >= settings.l1_webhook_disable_after_failures:
                    sub.status = "disabled"
            else:
                delivery.status = "failed"
                delay = backoff_seconds(delivery.attempts, settings, jitter=jitter)
                delivery.next_attempt_at = current_time + timedelta(seconds=delay)
            processed += 1

        await session.commit()
    return processed


class L1WebhookWatcher:
    """Background worker that polls active Kaspa L1 webhook subscriptions and delivers signed events."""

    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        engine: Any,
        client: httpx.AsyncClient,
        *,
        on_pass: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._maker = maker
        self._engine = engine
        self._client = client
        self._on_pass = on_pass
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="kasgate-l1-webhook-watcher")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_once(self) -> tuple[int, int]:
        settings = get_settings()
        enqueued = await poll_l1_subscriptions_once(self._maker, self._engine, settings)
        delivered = await deliver_due_l1_webhooks(self._maker, self._client, settings)
        if self._on_pass is not None:
            await self._on_pass()
        return enqueued, delivered

    async def _run(self) -> None:
        while not self._stop.is_set():
            settings = get_settings()
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("l1 webhook watcher pass failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=settings.l1_webhook_poll_interval_seconds)
