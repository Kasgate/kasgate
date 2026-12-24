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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bip340 import verify_schnorr
from app.config import Settings, get_settings
from app.deps import PaymentVerifier, get_db_session, get_engine, get_redis
from app.fees import FEE_VERSION_V2, X402_FEE_BPS_V2
from app.kaspa_types import payer_public_key, validate_kaspa_address
from app.merchant_showcase import validate_public_https_url
from app.models import (
    L1_WEBHOOK_BILLING_MODES,
    L1_WEBHOOK_EVENTS,
    L1_WEBHOOK_TEST_EVENT,
    L1WebhookDelivery,
    L1WebhookSubscription,
    Merchant,
    PrepaidBalance,
)
from app.payments import PaymentVerificationError, RpcUnavailableError
from app.prepaid import prepaid_challenge_key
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


def _to_utxo_item(entry: Mapping[str, Any], virtual_daa_score: int, item_cls: Any) -> Any:
    if isinstance(entry, item_cls):
        return entry
    outpoint = entry.get("outpoint") if isinstance(entry.get("outpoint"), Mapping) else {}
    utxo_entry = entry.get("utxoEntry") if isinstance(entry.get("utxoEntry"), Mapping) else {}
    tx_id = str(outpoint.get("transactionId") or outpoint.get("transaction_id") or entry.get("tx_id") or "").lower()
    output_index = int(
        outpoint.get("index") if outpoint.get("index") is not None else entry.get("output_index", entry.get("index", 0))
    )
    amount_sompi = int(
        utxo_entry.get("amount")
        if utxo_entry.get("amount") is not None
        else entry.get("amount_sompi", entry.get("amount", 0))
    )
    block_daa = int(
        utxo_entry.get("blockDaaScore")
        if utxo_entry.get("blockDaaScore") is not None
        else entry.get("block_daa_score", 0)
    )
    is_coinbase = bool(
        utxo_entry.get("isCoinbase") if utxo_entry.get("isCoinbase") is not None else entry.get("is_coinbase", False)
    )
    spk = utxo_entry.get("scriptPublicKey") if utxo_entry else entry.get("script_public_key_hex", "")
    if isinstance(spk, Mapping):
        script_version = int(spk.get("version", 0))
        script_hex = str(spk.get("scriptPublicKey") or spk.get("script") or "").lower()
    else:
        script_version = int(entry.get("script_version", 0))
        script_hex = str(spk or "").lower()
    confirmations = max(virtual_daa_score - block_daa, 0) if virtual_daa_score >= block_daa else 0
    return item_cls(
        tx_id=tx_id,
        output_index=output_index,
        amount_sompi=amount_sompi,
        block_daa_score=block_daa,
        is_coinbase=is_coinbase,
        confirmations_daa=confirmations,
        script_public_key_hex=script_hex,
        script_version=script_version,
    )


def _diff_utxo_snapshot(
    prev_snapshot: Mapping[str, Any],
    current_utxos: Sequence[Mapping[str, Any]],
    virtual_daa_score: int,
    *,
    min_confirmations: int = 10,
) -> tuple[dict[str, Any], list[Any]]:
    from app.kaspa_l1_inspector import KaspaUtxoItem, diff_address_utxo_snapshot

    items = [_to_utxo_item(entry, virtual_daa_score, KaspaUtxoItem) for entry in current_utxos]
    return diff_address_utxo_snapshot(
        dict(prev_snapshot),
        items,
        virtual_daa_score,
        min_confirmations=min_confirmations,
    )


async def _fetch_batch_utxos(engine: Any, addresses: Sequence[str]) -> list[dict[str, Any]]:
    if not addresses:
        return []
    if hasattr(engine, "utxos_for_addresses"):
        result = await engine.utxos_for_addresses(list(addresses))
        return list(result)
    if hasattr(engine, "get_utxos_by_addresses"):
        raw = await engine.get_utxos_by_addresses({"addresses": list(addresses)})
        if isinstance(raw, Mapping):
            entries = raw.get("entries", [])
            return [dict(item) for item in entries if isinstance(item, Mapping)]
        return list(raw)
    if hasattr(engine, "utxos_for_address"):
        collected: list[dict[str, Any]] = []
        for addr in addresses:
            entries = await engine.utxos_for_address(addr)
            collected.extend(entries)
        return collected
    raise RpcUnavailableError("Kaspa engine does not support UTXO lookups")


async def _seed_initial_snapshot(engine: Any, address: str, min_confirmations: int) -> dict[str, Any]:
    """Best-effort initial UTXO snapshot so historical outputs do not fire synthetic incoming events."""
    try:
        utxos = await _fetch_batch_utxos(engine, [address])
        daa_score = await engine.virtual_daa_score()
        snapshot, _events = _diff_utxo_snapshot({}, utxos, int(daa_score), min_confirmations=min_confirmations)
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


async def _debit_prepaid_balance(
    session: AsyncSession,
    redis: Redis,
    merchant: Merchant,
    prepaid_header: str | None,
    fee_sompi: int,
) -> tuple[bool, str | None]:
    """Atomically debit fee_sompi from a PrepaidBalance inside the caller's DB transaction.

    Supports either a signed X-KasGate-Prepaid debit header (verified against its Redis challenge)
    or a direct authenticated merchant balance debit (scoped strictly to merchant.id).
    """
    now = _now()
    target_merchant_id = merchant.id
    target_pubkey: str | None = None

    if prepaid_header:
        raw_hdr = prepaid_header.strip()
        try:
            debit_hdr = PrepaidDebitHeader.from_header(raw_hdr)
        except (ValidationError, ValueError):
            # Allow passing a Kaspa P2PK payer address scoped to this authenticated merchant's own balance.
            pubkey = payer_public_key(raw_hdr)
            if pubkey is None:
                return False, "invalid_prepaid_header"
            target_pubkey = pubkey
        else:
            from app.prepaid import StoredPrepaidChallenge

            try:
                stored_raw = await redis.get(prepaid_challenge_key(debit_hdr.nonce))
            except RedisError:
                return False, "service_unavailable"
            if stored_raw is None:
                return False, "prepaid_challenge_expired"
            try:
                stored = StoredPrepaidChallenge.from_json(stored_raw)
            except (ValidationError, ValueError):
                return False, "invalid_prepaid_header"
            if stored.amount_sompi < fee_sompi:
                return False, "insufficient_prepaid_challenge_amount"
            if not verify_schnorr(
                stored.message(debit_hdr.nonce).encode(),
                bytes.fromhex(stored.payer_public_key),
                bytes.fromhex(debit_hdr.signature),
            ):
                return False, "invalid_prepaid_signature"
            try:
                deleted = await redis.delete(prepaid_challenge_key(debit_hdr.nonce))
            except RedisError:
                return False, "service_unavailable"
            if not deleted:
                return False, "prepaid_nonce_replayed"
            target_merchant_id = stored.merchant_id
            target_pubkey = stored.payer_public_key

    where_clauses = [
        PrepaidBalance.merchant_id == target_merchant_id,
        PrepaidBalance.balance_sompi - PrepaidBalance.refund_hold_sompi >= fee_sompi,
        or_(PrepaidBalance.expires_at.is_(None), PrepaidBalance.expires_at > now),
    ]
    if target_pubkey is not None:
        where_clauses.append(PrepaidBalance.payer_public_key == target_pubkey)
        candidate_id_stmt = select(PrepaidBalance.id).where(*where_clauses).limit(1)
    else:
        candidate_id_stmt = (
            select(PrepaidBalance.id).where(*where_clauses).order_by(PrepaidBalance.balance_sompi.desc()).limit(1)
        )

    balance_id = (await session.execute(candidate_id_stmt)).scalar_one_or_none()
    if balance_id is None:
        return False, "insufficient_balance"

    from_credit = func.least(PrepaidBalance.credit_balance_sompi, fee_sompi)
    updated = (
        await session.execute(
            update(PrepaidBalance)
            .where(
                PrepaidBalance.id == balance_id,
                PrepaidBalance.balance_sompi - PrepaidBalance.refund_hold_sompi >= fee_sompi,
                or_(PrepaidBalance.expires_at.is_(None), PrepaidBalance.expires_at > now),
            )
            .values(
                balance_sompi=PrepaidBalance.balance_sompi - fee_sompi,
                debited_sompi=PrepaidBalance.debited_sompi + fee_sompi,
                credit_balance_sompi=PrepaidBalance.credit_balance_sompi - from_credit,
                updated_at=func.now(),
            )
            .returning(PrepaidBalance.id)
        )
    ).scalar_one_or_none()
    if updated is None:
        return False, "insufficient_balance"
    return True, None


async def _verify_402_payment(
    redis: Redis,
    engine: PaymentVerifier,
    settings: Settings,
    sig_header: str,
) -> JSONResponse | None:
    """Verify PAYMENT-SIGNATURE against its stored challenge with replay protection. Returns None on success."""
    try:
        signature = PaymentSignature.from_header(sig_header)
    except (ValidationError, ValueError):
        return await _issue_402_response(
            redis,
            settings,
            code="invalid_payment_header",
            detail="PAYMENT-SIGNATURE header is malformed or invalid.",
        )

    tx_key = f"{L1_TX_USED_PREFIX}{signature.txId}"
    nonce_key = f"{L1_NONCE_USED_PREFIX}{signature.nonce}"
    challenge_key = f"{L1_CHALLENGE_PREFIX}{signature.nonce}"

    try:
        tx_already_used = await redis.exists(tx_key)
        nonce_already_used = await redis.exists(nonce_key)
    except RedisError as exc:
        logger.exception("replay check failed for L1 webhook 402 payment")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment replay protection is temporarily unavailable.",
        ) from exc

    if tx_already_used or nonce_already_used:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "code": "payment_replayed",
                "detail": "This transaction or payment nonce was already used.",
            },
        )

    try:
        challenge_raw = await redis.get(challenge_key)
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment challenge store is temporarily unavailable.",
        ) from exc
    if challenge_raw is None:
        return await _issue_402_response(
            redis,
            settings,
            code="payment_expired",
            detail="The payment challenge is unknown or has expired; pay the fresh challenge.",
        )

    required = PaymentRequired.model_validate_json(challenge_raw)

    # Atomically claim tx and nonce before submitting to the node.
    try:
        tx_claimed = await redis.set(tx_key, "1", nx=True, ex=L1_REPLAY_TTL_SECONDS)
        nonce_claimed = await redis.set(nonce_key, "1", nx=True, ex=L1_REPLAY_TTL_SECONDS) if tx_claimed else False
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment replay protection is temporarily unavailable.",
        ) from exc
    if not tx_claimed or not nonce_claimed:
        if tx_claimed and not nonce_claimed:
            with contextlib.suppress(RedisError):
                await redis.delete(tx_key)
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "code": "payment_replayed",
                "detail": "This transaction or payment nonce was already used.",
            },
        )

    try:
        verified, tx = engine.verify(signature, required)
        await engine.resolve_inputs(signature, tx)
        verified = await engine.settle(tx, verified, required)
    except RpcUnavailableError as exc:
        with contextlib.suppress(RedisError):
            await redis.delete(tx_key, nonce_key)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Kaspa node unavailable during payment verification: {exc.message}",
        ) from exc
    except PaymentVerificationError as exc:
        with contextlib.suppress(RedisError):
            await redis.delete(tx_key, nonce_key)
        return await _issue_402_response(
            redis,
            settings,
            code=exc.code,
            detail=exc.message,
        )

    with contextlib.suppress(RedisError):
        await redis.delete(challenge_key)
        if verified.tx_id != signature.txId:
            await redis.set(f"{L1_TX_USED_PREFIX}{verified.tx_id}", "1", ex=L1_REPLAY_TTL_SECONDS)
    return None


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

    active_count = int(
        (
            await session.execute(
                select(func.count(L1WebhookSubscription.id)).where(
                    L1WebhookSubscription.merchant_id == merchant.id,
                    L1WebhookSubscription.status == "active",
                )
            )
        ).scalar_one()
    )
    if active_count >= settings.l1_webhook_max_active_per_merchant:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Active L1 webhook subscription cap reached "
                f"({settings.l1_webhook_max_active_per_merchant} maximum per merchant)."
            ),
        )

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

    if billing_mode == "prepaid":
        ok, err_code = await _debit_prepaid_balance(session, redis, merchant, prepaid_header, fee)
        if not ok:
            if err_code == "service_unavailable":
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Prepaid debit store is temporarily unavailable.",
                )
            if err_code == "prepaid_nonce_replayed":
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"code": err_code, "detail": "Prepaid debit nonce was already used."},
                )
            return JSONResponse(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                content={
                    "code": err_code or "insufficient_balance",
                    "detail": (
                        f"Spendable prepaid KAS balance is insufficient for L1 webhook creation ({fee} sompi required)."
                    ),
                },
            )
    else:
        if not sig_header:
            return await _issue_402_response(redis, settings)
        err_response = await _verify_402_payment(redis, engine, settings, sig_header)
        if err_response is not None:
            return err_response

    initial_snapshot = await _seed_initial_snapshot(engine, validated_address, payload.min_confirmations)
    plaintext_secret = generate_webhook_secret()
    now = _now()
    sub = L1WebhookSubscription(
        id=uuid.uuid4(),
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
    )
    session.add(sub)
    await session.commit()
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
            active_count = int(
                (
                    await session.execute(
                        select(func.count(L1WebhookSubscription.id)).where(
                            L1WebhookSubscription.merchant_id == merchant.id,
                            L1WebhookSubscription.status == "active",
                            L1WebhookSubscription.id != sub.id,
                        )
                    )
                ).scalar_one()
            )
            if active_count >= settings.l1_webhook_max_active_per_merchant:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"Active L1 webhook subscription cap reached "
                        f"({settings.l1_webhook_max_active_per_merchant} maximum per merchant)."
                    ),
                )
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


def _extract_utxo_address(entry: Mapping[str, Any]) -> str | None:
    addr = entry.get("address")
    if isinstance(addr, str) and addr:
        return addr.strip().lower()
    return None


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
        try:
            all_utxos = await _fetch_batch_utxos(engine, unique_addresses)
            virtual_daa = int(await engine.virtual_daa_score())
        except Exception as exc:
            logger.warning("l1 webhook watcher poll failed: %s", exc)
            return 0

        utxos_by_address: dict[str, list[dict[str, Any]]] = {addr: [] for addr in unique_addresses}
        for entry in all_utxos:
            addr = _extract_utxo_address(entry)
            if addr is not None and addr in utxos_by_address:
                utxos_by_address[addr].append(entry)

        hour_ago = current_time - timedelta(hours=1)
        for sub in subs:
            addr_utxos = utxos_by_address.get(sub.address, [])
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
