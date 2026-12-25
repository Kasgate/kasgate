"""Authenticated merchant email verification for wallet signed up merchants.

Wallet registration stores an optional contact email without verifying it, and `/v1/auth/email/*` deliberately
refuses to log in (or verify) an email whose `email_verified_at` is NULL. These two routes let an already
authenticated merchant prove control of an email address with a 6 digit code:

* `POST /api/merchant/email/request` sends a code to the requested address.
* `POST /api/merchant/email/verify` checks the code and sets `merchant.email` and `merchant.email_verified_at`.

Codes live in their own OTP scope (`merchant_email_verify`) bound to `"{merchant_id}:{normalized_email}"`, so a
login or step up code, or a code issued to another merchant, can never be redeemed here.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime
from typing import Annotated, Any, Final

import httpx
from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_db_session, get_http_client, get_redis
from app.models import Merchant
from app.security import RateLimit, enforce_rate_limit, get_current_merchant
from app.walletless_auth import (
    _deliver_email,
    _email_delivery_available,
    _merchants_by_email,
    _normalize_email,
    _store_otp,
    _verify_and_burn_otp,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["merchant-email"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
RedisDep = Annotated[Redis, Depends(get_redis)]
HttpClient = Annotated[httpx.AsyncClient, Depends(get_http_client)]

OTP_SCOPE: Final[str] = "merchant_email_verify"
NO_STORE: Final[dict[str, str]] = {"Cache-Control": "no-store"}

# Reuse the existing email OTP limits (per 15 minutes), under distinct route names so the counters are separate
# from the login and step up flows.
RATE_LIMIT_MERCHANT_EMAIL_REQUEST_MERCHANT = RateLimit(
    "merchant_email_req_merchant", "rl_email_otp_request_per_email_per_15m", 900
)
RATE_LIMIT_MERCHANT_EMAIL_REQUEST_EMAIL = RateLimit(
    "merchant_email_req_email", "rl_email_otp_request_per_email_per_15m", 900
)
RATE_LIMIT_MERCHANT_EMAIL_VERIFY_MERCHANT = RateLimit(
    "merchant_email_ver_merchant", "rl_email_otp_verify_per_email_per_15m", 900
)
RATE_LIMIT_MERCHANT_EMAIL_VERIFY_EMAIL = RateLimit(
    "merchant_email_ver_email", "rl_email_otp_verify_per_email_per_15m", 900
)


def _err(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "detail": message, "message": message},
        headers=NO_STORE,
    )


def _ok(content: Any) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_200_OK, content=content, headers=NO_STORE)


def _email_taken() -> JSONResponse:
    return _err(
        status.HTTP_409_CONFLICT,
        "email_already_registered",
        "this email address is already registered to another merchant",
    )


def _delivery_unavailable() -> JSONResponse:
    return _err(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "email_delivery_unavailable",
        "email delivery is currently unavailable",
    )


def _otp_subject(merchant: Merchant, email: str) -> str:
    return f"{merchant.id}:{email}"


def _email_hash(email: str) -> str:
    return hashlib.sha256(email.encode("utf-8")).hexdigest()


def dev_sink_key(merchant_id: object, email: str) -> str:
    """Testnet 10 dev sink key for the code sent to `email` on behalf of `merchant_id`."""
    return f"test_merchant_email_otp:{merchant_id}:{email}"


async def _owned_by_other(session: AsyncSession, merchant: Merchant, email: str) -> bool:
    return any(m.id != merchant.id for m in await _merchants_by_email(session, email))


def _replaces_verified_email(merchant: Merchant, email: str) -> bool:
    """True when the merchant already has a verified email and `email` is a different address."""
    return merchant.email_verified_at is not None and email != (merchant.email or "").strip().lower()


def _email_already_verified() -> JSONResponse:
    return _err(
        status.HTTP_409_CONFLICT,
        "email_already_verified",
        "An email address is already verified on this account.",
    )


def _same_verified_email(merchant: Merchant, email: str) -> bool:
    return merchant.email is not None and merchant.email.lower() == email and merchant.email_verified_at is not None


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class MerchantEmailRequestBody(_Strict):
    email: str = Field(min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def _v_email(cls, v: str) -> str:
        return _normalize_email(v)


class MerchantEmailVerifyBody(_Strict):
    email: str = Field(min_length=3, max_length=320)
    code: str = Field(pattern=r"^[0-9]{6}$")

    @field_validator("email")
    @classmethod
    def _v_email(cls, v: str) -> str:
        return _normalize_email(v)


@router.post("/api/merchant/email/request", status_code=status.HTTP_200_OK)
async def merchant_email_request(
    payload: MerchantEmailRequestBody,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
    http_client: HttpClient,
) -> JSONResponse:
    email = payload.email
    await enforce_rate_limit(redis, RATE_LIMIT_MERCHANT_EMAIL_REQUEST_MERCHANT, f"merchant:{merchant.id}")
    await enforce_rate_limit(redis, RATE_LIMIT_MERCHANT_EMAIL_REQUEST_EMAIL, f"email:{_email_hash(email)}")
    if _replaces_verified_email(merchant, email):
        return _email_already_verified()
    if await _owned_by_other(session, merchant, email):
        return _email_taken()
    if _same_verified_email(merchant, email):
        return _ok({"sent": False, "already_verified": True, "email": email})
    if not _email_delivery_available():
        return _delivery_unavailable()
    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        await _store_otp(
            redis,
            scope=OTP_SCOPE,
            subject=_otp_subject(merchant, email),
            code=code,
            merchant_id=str(merchant.id),
        )
        await _deliver_email(
            http_client,
            redis,
            to_email=email,
            subject="Your KasGate email verification code",
            text_body=(
                f"Your KasGate 6 digit email verification code is: {code}\n\n"
                "This code expires in 10 minutes. If you did not request it, ignore this message."
            ),
            dev_sink_key=dev_sink_key(merchant.id, email),
            dev_sink_value=code,
        )
    except (RedisError, httpx.HTTPError, RuntimeError):
        logger.exception("failed to issue merchant email verification code")
        return _delivery_unavailable()
    return _ok({"sent": True})


@router.post("/api/merchant/email/verify", status_code=status.HTTP_200_OK)
async def merchant_email_verify(
    payload: MerchantEmailVerifyBody,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: RedisDep,
) -> JSONResponse:
    email = payload.email
    await enforce_rate_limit(redis, RATE_LIMIT_MERCHANT_EMAIL_VERIFY_MERCHANT, f"merchant:{merchant.id}")
    await enforce_rate_limit(redis, RATE_LIMIT_MERCHANT_EMAIL_VERIFY_EMAIL, f"email:{_email_hash(email)}")
    try:
        verified = await _verify_and_burn_otp(
            redis, scope=OTP_SCOPE, subject=_otp_subject(merchant, email), code=payload.code
        )
    except RedisError:
        logger.exception("could not verify merchant email code")
        return _err(
            status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "email verification is temporarily unavailable"
        )
    if not verified:
        return _err(status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_code", "invalid or expired verification code")

    locked = (
        await session.execute(
            select(Merchant)
            .where(Merchant.id == merchant.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None or not locked.is_active:
        await session.rollback()
        return _err(status.HTTP_403_FORBIDDEN, "merchant_disabled", "merchant account is disabled")
    if _replaces_verified_email(locked, email):
        await session.rollback()
        return _email_already_verified()
    if await _owned_by_other(session, locked, email):
        await session.rollback()
        return _email_taken()
    if not _same_verified_email(locked, email):
        locked.email = email
        locked.email_verified_at = datetime.now(UTC)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return _email_taken()
    await session.refresh(locked)
    verified_at = locked.email_verified_at
    return _ok(
        {
            "email": locked.email,
            "email_verified": verified_at is not None,
            "email_verified_at": verified_at.isoformat() if verified_at is not None else None,
        }
    )
