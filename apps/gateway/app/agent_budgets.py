"""Scoped agent budget keys: merchant CRUD API and atomic /p/{slug} spend enforcement."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.deps import get_db_session, get_redis
from app.kaspa_types import payer_public_key
from app.models import (
    AGENT_BUDGET_KEY_PREFIX,
    AGENT_BUDGET_STATUS_ACTIVE,
    AGENT_BUDGET_STATUS_EXPIRED,
    AGENT_BUDGET_STATUS_REVOKED,
    LEDGER_KIND_AGENT_BUDGET_DEBIT,
    LEDGER_KIND_AGENT_BUDGET_REFUND,
    AgentBudgetKey,
    Endpoint,
    Merchant,
    PrepaidBalance,
    PrepaidLedgerEntry,
)
from app.security import RateLimit, RateLimited, enforce_rate_limit, get_current_merchant, rate_limit_subject

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent-budgets", tags=["agent-budgets"])
agent_self_router = APIRouter(prefix="/v1/agent", tags=["agent-budgets"])
_SELF_READ_IP_LIMIT: Final = RateLimit("agent_budget_self_ip", "rl_unpaid_proxy_per_minute", 60)
_SELF_READ_KEY_LIMIT: Final = RateLimit("agent_budget_self_key", "rl_receipt_lookup_per_minute", 60)

AGENT_BUDGET_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^kgb_[A-Za-z0-9_.-]{1,256}$")
AGENT_BUDGET_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
AGENT_BUDGET_MAX_SLUGS: Final[int] = 50
AGENT_BUDGET_LABEL_MAX: Final[int] = 120
AGENT_BUDGET_MAX_SOMPI: Final[int] = (1 << 63) - 1
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_NO_STORE_HEADERS: Final[dict[str, str]] = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _today_utc(now: datetime | None = None) -> str:
    return (now or _now()).astimezone(UTC).date().isoformat()


def hash_agent_budget_key(raw_key: str) -> str:
    """Return the lowercase SHA-256 hex digest of a raw kgb_... key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_agent_budget_key() -> tuple[str, str, str]:
    """Mint a cryptographically random kgb_... key and return (raw_key, key_prefix, key_hash)."""
    raw_key = f"{AGENT_BUDGET_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    return raw_key, raw_key[:12], hash_agent_budget_key(raw_key)


def effective_key_status(row: AgentBudgetKey, now: datetime) -> str:
    """Compute display/enforcement status: revoked wins, then expired, then active."""
    if row.status == AGENT_BUDGET_STATUS_REVOKED:
        return AGENT_BUDGET_STATUS_REVOKED
    if row.status == AGENT_BUDGET_STATUS_EXPIRED:
        return AGENT_BUDGET_STATUS_EXPIRED
    if row.expires_at is not None and _as_utc(row.expires_at) <= now:
        return AGENT_BUDGET_STATUS_EXPIRED
    return AGENT_BUDGET_STATUS_ACTIVE


def effective_spent_today(row: AgentBudgetKey, now: datetime) -> int:
    """Return today's spend in sompi, automatically resetting to 0 after UTC midnight rollover."""
    return row.spent_today_sompi if row.spent_today_date == _today_utc(now) else 0


def serialize_agent_budget_key(row: AgentBudgetKey, now: datetime | None = None) -> dict[str, Any]:
    """Serialize an AgentBudgetKey for API responses. Never includes key_hash or plaintext secret."""
    current = now or _now()
    slugs = list(row.allowed_endpoint_slugs) if row.allowed_endpoint_slugs else None
    return {
        "id": str(row.id),
        "key_prefix": row.key_prefix,
        "label": row.label,
        "max_per_call_sompi": row.max_per_call_sompi,
        "daily_limit_sompi": row.daily_limit_sompi,
        "total_limit_sompi": row.total_limit_sompi,
        "spent_today_sompi": effective_spent_today(row, current),
        "spent_total_sompi": row.spent_total_sompi,
        "allowed_endpoint_slugs": slugs,
        "expires_at": _as_utc(row.expires_at).isoformat() if row.expires_at is not None else None,
        "status": effective_key_status(row, current),
        "created_at": _as_utc(row.created_at).isoformat() if row.created_at is not None else None,
        "last_used_at": _as_utc(row.last_used_at).isoformat() if row.last_used_at is not None else None,
    }


class AgentBudgetKeyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=AGENT_BUDGET_LABEL_MAX)
    max_per_call_sompi: int = Field(ge=1, le=AGENT_BUDGET_MAX_SOMPI)
    daily_limit_sompi: int = Field(ge=1, le=AGENT_BUDGET_MAX_SOMPI)
    total_limit_sompi: int = Field(ge=1, le=AGENT_BUDGET_MAX_SOMPI)
    allowed_endpoint_slugs: list[str] | None = None
    expires_at: datetime | None = None

    @field_validator("max_per_call_sompi", "daily_limit_sompi", "total_limit_sompi", mode="before")
    @classmethod
    def _reject_bool_caps(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("sompi limit must be a positive integer")
        return value

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("label must not be blank")
        if len(cleaned) > AGENT_BUDGET_LABEL_MAX:
            raise ValueError(f"label must be at most {AGENT_BUDGET_LABEL_MAX} characters")
        if _CONTROL_CHAR_RE.search(cleaned):
            raise ValueError("label must not contain control characters")
        return cleaned

    @field_validator("allowed_endpoint_slugs")
    @classmethod
    def _validate_slugs(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) > AGENT_BUDGET_MAX_SLUGS:
            raise ValueError(f"at most {AGENT_BUDGET_MAX_SLUGS} allowed endpoint slugs are permitted")
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in value:
            slug = raw.strip().lower()
            if not AGENT_BUDGET_SLUG_RE.fullmatch(slug):
                raise ValueError(f"invalid endpoint slug: {raw!r}")
            if slug not in seen:
                seen.add(slug)
                normalized.append(slug)
        return normalized or None

    @field_validator("expires_at")
    @classmethod
    def _validate_expires_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        utc_value = _as_utc(value)
        if utc_value <= _now():
            raise ValueError("expires_at must be in the future")
        return utc_value

    @model_validator(mode="after")
    def _validate_cap_ordering(self) -> AgentBudgetKeyCreateRequest:
        if self.max_per_call_sompi > self.daily_limit_sompi:
            raise ValueError("max_per_call_sompi must be less than or equal to daily_limit_sompi")
        if self.daily_limit_sompi > self.total_limit_sompi:
            raise ValueError("daily_limit_sompi must be less than or equal to total_limit_sompi")
        return self


@router.get("/keys")
async def list_agent_budget_keys(
    response: Response,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """List the authenticated account's scoped agent budget keys (never reveals secrets or hashes)."""
    now = _now()
    rows = (
        (
            await session.execute(
                select(AgentBudgetKey)
                .where(AgentBudgetKey.merchant_id == merchant.id)
                .order_by(AgentBudgetKey.created_at.desc(), AgentBudgetKey.id.desc())
            )
        )
        .scalars()
        .all()
    )
    for header_name, header_value in _NO_STORE_HEADERS.items():
        response.headers[header_name] = header_value
    return {"keys": [serialize_agent_budget_key(row, now) for row in rows]}


@router.post("/keys", status_code=status.HTTP_201_CREATED)
async def create_agent_budget_key(
    payload: AgentBudgetKeyCreateRequest,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    """Create a scoped agent budget key. Returns the plaintext kgb_... key once with Cache-Control: no-store."""
    write_limit = RateLimit("agent_budget_write", "rl_agent_budget_write_per_minute", 60)
    await enforce_rate_limit(redis, write_limit, str(merchant.id))

    now = _now()
    # Lock the owning merchant row so concurrent POST /keys cannot bypass the active-key cap.
    locked_merchant = (
        await session.execute(select(Merchant.id).where(Merchant.id == merchant.id).with_for_update())
    ).scalar_one_or_none()
    if locked_merchant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Merchant account not found")

    active_count = int(
        (
            await session.execute(
                select(func.count(AgentBudgetKey.id)).where(
                    AgentBudgetKey.merchant_id == merchant.id,
                    AgentBudgetKey.status == AGENT_BUDGET_STATUS_ACTIVE,
                    or_(AgentBudgetKey.expires_at.is_(None), AgentBudgetKey.expires_at > now),
                )
            )
        ).scalar_one()
    )
    if active_count >= settings.agent_budget_max_active_per_merchant:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Maximum of {settings.agent_budget_max_active_per_merchant} active agent budget keys reached",
        )

    raw_key, key_prefix, key_hash = generate_agent_budget_key()
    row = AgentBudgetKey(
        merchant_id=merchant.id,
        key_prefix=key_prefix,
        key_hash=key_hash,
        label=payload.label,
        max_per_call_sompi=payload.max_per_call_sompi,
        daily_limit_sompi=payload.daily_limit_sompi,
        total_limit_sompi=payload.total_limit_sompi,
        spent_today_sompi=0,
        spent_today_date=_today_utc(now),
        spent_total_sompi=0,
        allowed_endpoint_slugs=payload.allowed_endpoint_slugs,
        expires_at=payload.expires_at,
        status=AGENT_BUDGET_STATUS_ACTIVE,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)

    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"key": raw_key, "item": serialize_agent_budget_key(row, now)},
        headers=_NO_STORE_HEADERS,
    )


@router.post("/keys/{key_id}/revoke")
async def revoke_agent_budget_key(
    key_id: uuid.UUID,
    response: Response,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Revoke an agent budget key idempotently. Strict ownership isolation returns 404 cross-tenant."""
    write_limit = RateLimit("agent_budget_write", "rl_agent_budget_write_per_minute", 60)
    await enforce_rate_limit(redis, write_limit, str(merchant.id))

    row = (
        await session.execute(
            select(AgentBudgetKey)
            .where(AgentBudgetKey.id == key_id, AgentBudgetKey.merchant_id == merchant.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent budget key not found")

    now = _now()
    if row.status != AGENT_BUDGET_STATUS_REVOKED:
        row.status = AGENT_BUDGET_STATUS_REVOKED
        row.revoked_at = now
        await session.commit()
        await session.refresh(row)
        item = serialize_agent_budget_key(row, now)
    else:
        item = serialize_agent_budget_key(row, now)
        await session.rollback()

    for header_name, header_value in _NO_STORE_HEADERS.items():
        response.headers[header_name] = header_value
    return {"item": item}


# ---------------------------------------------------------------- /p/{slug} enforcement


@dataclasses.dataclass(frozen=True, slots=True)
class AgentBudgetDebitResult:
    key_id: uuid.UUID
    balance_id: uuid.UUID
    ledger_entry_id: uuid.UUID
    price_sompi: int
    from_credit_sompi: int
    balance_after_sompi: int
    spend_date: str


@dataclasses.dataclass(frozen=True, slots=True)
class AgentBudgetRejection:
    status_code: int
    code: str
    message: str
    details: dict[str, Any] = dataclasses.field(default_factory=dict)


async def _find_agent_key(session: AsyncSession, raw_key: str) -> AgentBudgetKey | None:
    candidate = raw_key.strip()
    if not AGENT_BUDGET_KEY_RE.fullmatch(candidate):
        return None
    key_hash = hash_agent_budget_key(candidate)
    row = (
        await session.execute(select(AgentBudgetKey).where(AgentBudgetKey.key_hash == key_hash))
    ).scalar_one_or_none()
    if row is None or not hmac.compare_digest(row.key_hash, key_hash):
        return None
    return row


async def resolve_active_agent_key_identity(session: AsyncSession, raw_key: str) -> str | None:
    """Return a scoped idempotency identity for an active key, or None if invalid/revoked/expired."""
    row = await _find_agent_key(session, raw_key)
    if row is None or effective_key_status(row, _now()) != AGENT_BUDGET_STATUS_ACTIVE:
        return None
    return f"agent_key:{row.id}"


async def debit_agent_budget_key(
    session: AsyncSession,
    *,
    raw_key: str,
    endpoint: Endpoint,
    price_sompi: int,
    now: datetime | None = None,
) -> AgentBudgetDebitResult | AgentBudgetRejection:
    """Atomically authenticate a kgb_... key, enforce all budget caps, and debit the owner's prepaid balance.

    Lock ordering is deterministic: AgentBudgetKey FOR UPDATE first, then PrepaidBalance FOR UPDATE, matching
    refund_agent_budget_debit to prevent deadlocks under concurrent traffic.
    """
    candidate = raw_key.strip()
    if not AGENT_BUDGET_KEY_RE.fullmatch(candidate):
        return AgentBudgetRejection(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="invalid_agent_key",
            message="invalid or unrecognized agent budget key",
        )

    current = now or _now()
    endpoint_slug = endpoint.slug
    endpoint_merchant_id = endpoint.merchant_id
    key_hash = hash_agent_budget_key(candidate)

    # Lock AgentBudgetKey row first (deterministic lock order).
    key = (
        await session.execute(select(AgentBudgetKey).where(AgentBudgetKey.key_hash == key_hash).with_for_update())
    ).scalar_one_or_none()
    if key is None or not hmac.compare_digest(key.key_hash, key_hash):
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="invalid_agent_key",
            message="invalid or unrecognized agent budget key",
        )

    owner = await session.get(Merchant, key.merchant_id)
    if owner is None or not owner.is_active:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="invalid_agent_key",
            message="invalid or unrecognized agent budget key",
        )

    if key.status == AGENT_BUDGET_STATUS_REVOKED:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="agent_key_revoked",
            message="this agent budget key has been revoked",
        )

    if key.status == AGENT_BUDGET_STATUS_EXPIRED or (key.expires_at is not None and _as_utc(key.expires_at) <= current):
        if key.status != AGENT_BUDGET_STATUS_EXPIRED:
            key.status = AGENT_BUDGET_STATUS_EXPIRED
            await session.commit()
        else:
            await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="agent_key_expired",
            message="this agent budget key has expired",
        )

    if key.allowed_endpoint_slugs and endpoint_slug not in key.allowed_endpoint_slugs:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            code="endpoint_not_allowed",
            message=f"agent budget key is not permitted to call endpoint '{endpoint_slug}'",
            details={"endpoint_slug": endpoint_slug},
        )

    # UTC day rollover before checking daily cap.
    today_utc = _today_utc(current)
    if key.spent_today_date != today_utc:
        key.spent_today_sompi = 0
        key.spent_today_date = today_utc

    max_per_call = key.max_per_call_sompi
    daily_limit = key.daily_limit_sompi
    total_limit = key.total_limit_sompi
    spent_today = key.spent_today_sompi
    spent_total = key.spent_total_sompi

    if price_sompi > max_per_call:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            code="per_call_limit_exceeded",
            message="call price exceeds this agent budget key's per-call limit",
            details={
                "price_sompi": price_sompi,
                "max_per_call_sompi": max_per_call,
            },
        )

    remaining_today = max(0, daily_limit - spent_today)
    if spent_today + price_sompi > daily_limit:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            code="daily_limit_exceeded",
            message="call would exceed this agent budget key's daily spend limit",
            details={
                "price_sompi": price_sompi,
                "spent_today_sompi": spent_today,
                "daily_limit_sompi": daily_limit,
                "remaining_today_sompi": remaining_today,
            },
        )

    remaining_total = max(0, total_limit - spent_total)
    if spent_total + price_sompi > total_limit:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            code="total_limit_exceeded",
            message="call would exceed this agent budget key's total spend limit",
            details={
                "price_sompi": price_sompi,
                "spent_total_sompi": spent_total,
                "total_limit_sompi": total_limit,
                "remaining_total_sompi": remaining_total,
            },
        )

    # Backing prepaid balance is strictly tenant-isolated to the key owner's own Kaspa address
    # held with the target endpoint's merchant.
    owner_pubkey: str | None = None
    if owner.kaspa_address:
        try:
            owner_pubkey = payer_public_key(owner.kaspa_address)
        except ValueError:
            owner_pubkey = None

    if owner_pubkey is None:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            code="insufficient_prepaid_balance",
            message="account has no backing prepaid balance for this endpoint",
            details={"price_sompi": price_sompi, "available_sompi": 0},
        )

    balance = (
        await session.execute(
            select(PrepaidBalance)
            .where(
                PrepaidBalance.merchant_id == endpoint_merchant_id,
                PrepaidBalance.payer_public_key == owner_pubkey,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    spendable = 0
    if balance is not None and (balance.expires_at is None or _as_utc(balance.expires_at) > current):
        spendable = max(0, balance.balance_sompi - balance.refund_hold_sompi)

    if balance is None or spendable < price_sompi:
        await session.rollback()
        return AgentBudgetRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            code="insufficient_prepaid_balance",
            message="prepaid balance is insufficient to cover this call",
            details={"price_sompi": price_sompi, "available_sompi": spendable},
        )

    from_credit = min(balance.credit_balance_sompi, price_sompi)
    balance.balance_sompi -= price_sompi
    balance.debited_sompi += price_sompi
    balance.credit_balance_sompi -= from_credit

    key.spent_today_sompi += price_sompi
    key.spent_total_sompi += price_sompi
    key.last_used_at = current

    ledger_entry = PrepaidLedgerEntry(
        balance_id=balance.id,
        merchant_id=endpoint_merchant_id,
        payer_address=balance.payer_address,
        kind=LEDGER_KIND_AGENT_BUDGET_DEBIT,
        direction="debit",
        amount_sompi=price_sompi,
        balance_after_sompi=balance.balance_sompi,
        note=f"agent_key:{key.id}:{endpoint_slug}"[:300],
    )
    session.add(ledger_entry)
    await session.flush()
    ledger_id = ledger_entry.id
    balance_id = balance.id
    balance_after = balance.balance_sompi
    key_id = key.id
    await session.commit()

    return AgentBudgetDebitResult(
        key_id=key_id,
        balance_id=balance_id,
        ledger_entry_id=ledger_id,
        price_sompi=price_sompi,
        from_credit_sompi=from_credit,
        balance_after_sompi=balance_after,
        spend_date=today_utc,
    )


async def refund_agent_budget_debit(
    session: AsyncSession,
    *,
    debit: AgentBudgetDebitResult,
    endpoint_slug: str,
    reason: str,
) -> int | None:
    """Reverse an agent budget debit after upstream failure (restores both prepaid balance and key spend)."""
    try:
        key = (
            await session.execute(select(AgentBudgetKey).where(AgentBudgetKey.id == debit.key_id).with_for_update())
        ).scalar_one_or_none()
        balance = (
            await session.execute(select(PrepaidBalance).where(PrepaidBalance.id == debit.balance_id).with_for_update())
        ).scalar_one_or_none()
        if balance is None:
            await session.rollback()
            return None

        balance.balance_sompi += debit.price_sompi
        balance.debited_sompi = max(0, balance.debited_sompi - debit.price_sompi)
        max_credit_balance = min(balance.credited_sompi, max(0, balance.balance_sompi - balance.refund_hold_sompi))
        balance.credit_balance_sompi = min(max_credit_balance, balance.credit_balance_sompi + debit.from_credit_sompi)

        if key is not None:
            key.spent_total_sompi = max(0, key.spent_total_sompi - debit.price_sompi)
            if key.spent_today_date == debit.spend_date:
                key.spent_today_sompi = max(0, key.spent_today_sompi - debit.price_sompi)

        session.add(
            PrepaidLedgerEntry(
                balance_id=balance.id,
                merchant_id=balance.merchant_id,
                payer_address=balance.payer_address,
                kind=LEDGER_KIND_AGENT_BUDGET_REFUND,
                direction="credit",
                amount_sompi=debit.price_sompi,
                balance_after_sompi=balance.balance_sompi,
                note=f"agent_key_refund:{debit.key_id}:{endpoint_slug}:{reason}"[:300],
            )
        )
        balance_after = balance.balance_sompi
        await session.commit()
        return balance_after
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("failed to refund agent budget debit %s", debit.ledger_entry_id)
        return None


# ---------------------------------------------------------------- agent-facing read of its own budget


class AgentBudgetSelfLimits(BaseModel):
    """Limits and spending of the single agent budget key that authenticated the request."""

    model_config = ConfigDict(extra="forbid")

    asset: Literal["KAS"]
    max_per_call_sompi: int
    daily_limit_sompi: int
    total_limit_sompi: int
    spent_today_sompi: int
    spent_total_sompi: int
    expires_at: str | None
    status: Literal["active"]


def _self_error(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"error": code, "code": code, "message": message},
        headers=_NO_STORE_HEADERS,
    )


@agent_self_router.get("/limits", response_model=AgentBudgetSelfLimits)
async def get_agent_self_limits(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    agent_key: Annotated[
        str | None,
        Header(alias="X-KasGate-Agent-Key", description="The agent's own kgb_ budget key."),
    ] = None,
) -> JSONResponse:
    """Read the limits and spending of the kgb_ budget key presented in X-KasGate-Agent-Key."""
    try:
        await enforce_rate_limit(redis, _SELF_READ_IP_LIMIT, rate_limit_subject(request))
        return await _read_agent_self_limits(request, session, redis, agent_key)
    except RateLimited as exc:
        response = exc.response()
        response.headers.update(_NO_STORE_HEADERS)
        return response
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **_NO_STORE_HEADERS}
        raise


async def _read_agent_self_limits(
    request: Request, session: AsyncSession, redis: Redis, agent_key: str | None
) -> JSONResponse:
    invalid = _self_error("invalid_agent_key", "invalid or unrecognized agent budget key")
    if not agent_key or len(request.headers.getlist("X-KasGate-Agent-Key")) != 1:
        return invalid
    key = await _find_agent_key(session, agent_key)
    if key is None:
        return invalid
    owner_active = (
        await session.execute(select(Merchant.is_active).where(Merchant.id == key.merchant_id))
    ).scalar_one_or_none()
    if not owner_active:
        return invalid
    now = _now()
    key_status = effective_key_status(key, now)
    if key_status == AGENT_BUDGET_STATUS_REVOKED:
        return _self_error("agent_key_revoked", "this agent budget key has been revoked")
    if key_status != AGENT_BUDGET_STATUS_ACTIVE:
        return _self_error("agent_key_expired", "this agent budget key has expired")

    await enforce_rate_limit(redis, _SELF_READ_KEY_LIMIT, str(key.id))
    body = AgentBudgetSelfLimits(
        asset="KAS",
        max_per_call_sompi=key.max_per_call_sompi,
        daily_limit_sompi=key.daily_limit_sompi,
        total_limit_sompi=key.total_limit_sompi,
        spent_today_sompi=effective_spent_today(key, now),
        spent_total_sompi=key.spent_total_sompi,
        expires_at=_as_utc(key.expires_at).isoformat() if key.expires_at is not None else None,
        status="active",
    )
    return JSONResponse(content=body.model_dump(mode="json"), headers=_NO_STORE_HEADERS)
