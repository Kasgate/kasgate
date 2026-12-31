"""Walletless merchant onboarding: Email 6-digit OTP, WebAuthn Passkeys, Step-Up Re-Auth, and Payout Setup."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal, cast

import httpx
from email_validator import EmailNotValidError, validate_email
from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError, WatchError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement

from app.config import get_settings
from app.deps import get_db_session, get_http_client, get_redis
from app.kaspa_types import validate_kaspa_address
from app.models import Merchant, MerchantPasskey, MerchantPayoutProfile, StablecoinSettlement
from app.pay_addresses import SettlementAddressError, validate_settlement_address
from app.schemas import MerchantRead, PayoutProfileRead
from app.security import (
    RATE_LIMIT_EMAIL_OTP_REQUEST_EMAIL,
    RATE_LIMIT_EMAIL_OTP_REQUEST_IP,
    RATE_LIMIT_EMAIL_OTP_VERIFY_EMAIL,
    RATE_LIMIT_EMAIL_OTP_VERIFY_IP,
    RATE_LIMIT_PASSKEY_AUTH,
    RATE_LIMIT_PAYOUT_UPDATE,
    consume_wallet_proof,
    create_session,
    enforce_rate_limit,
    generate_api_key,
    get_current_merchant,
    hash_api_key,
    limit_by_ip,
    rate_limit_subject,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["auth"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]

EMAIL_OTP_TTL_SECONDS: Final[int] = 600
EMAIL_OTP_MAX_ATTEMPTS: Final[int] = 5
TEST_OTP_TTL_SECONDS: Final[int] = 300
WEBAUTHN_CHALLENGE_TTL_SECONDS: Final[int] = 300
STEP_UP_TOKEN_TTL_SECONDS: Final[int] = 300
STEP_UP_SCOPE_PAYOUT_UPDATE: Final[str] = "payout_update"
RESEND_EMAILS_URL: Final[str] = "https://api.resend.com/emails"
UNIFORM_OTP_MESSAGE: Final[str] = "If that email can be used, a 6-digit code has been sent."

NO_STORE: Final[dict[str, str]] = {"Cache-Control": "no-store"}

PayoutMode = Literal["kas", "stablecoin"]
SettlementAssetSlug = Literal["usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"]

_SETTLEMENT_SLUG_MAP: Final[dict[str, tuple[str, str]]] = {
    "usdc:base": ("USDC", "base"),
    "usdt:base": ("USDT", "base"),
    "usdt:bnb": ("USDT", "bnb"),
    "usdt:solana": ("USDT", "solana"),
}


def _err(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "detail": message, "message": message},
        headers=NO_STORE,
    )


def _ok(content: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content, headers=NO_STORE)


def _normalize_email(raw: str) -> str:
    cleaned = raw.strip().lower()
    try:
        validated = validate_email(cleaned, check_deliverability=False)
    except EmailNotValidError as exc:
        raise ValueError("invalid email address") from exc
    return str(validated.normalized).lower()


def _redact_email(email: str) -> str:
    local, _, domain = email.partition("@")
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def _otp_hmac(scope: str, subject: str, code: str) -> str:
    secret = get_settings().encryption_key.encode("utf-8")
    msg = f"{scope}:{subject}:{code}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _otp_redis_key(scope: str, subject: str) -> str:
    digest = hashlib.sha256(subject.encode("utf-8")).hexdigest()
    return f"kasgate:email_otp:{scope}:{digest}"


def _step_up_redis_key(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"kasgate:step_up:{digest}"


def _email_delivery_available() -> bool:
    settings = get_settings()
    if settings.resend_api_key is not None:
        return True
    return settings.kaspa_network == "kaspa:testnet-10" and settings.email_dev_sink_enabled


async def _deliver_email(
    http_client: httpx.AsyncClient,
    redis: Redis,
    *,
    to_email: str,
    subject: str,
    text_body: str,
    dev_sink_key: str | None = None,
    dev_sink_value: str | None = None,
) -> None:
    settings = get_settings()
    if settings.resend_api_key is not None:
        resp = await http_client.post(
            RESEND_EMAILS_URL,
            headers={
                "Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}",
                "Content-Type": "application/json",
            },
            json={
                "from": settings.email_from,
                "to": [to_email],
                "subject": subject,
                "text": text_body,
            },
            timeout=10.0,
        )
        if resp.status_code >= 400:
            logger.error("Resend email delivery failed with status %s", resp.status_code)
            raise RuntimeError(f"Resend returned HTTP {resp.status_code}")
        return
    if settings.kaspa_network == "kaspa:testnet-10" and settings.email_dev_sink_enabled:
        if dev_sink_key is not None and dev_sink_value is not None:
            await redis.set(dev_sink_key, dev_sink_value, ex=TEST_OTP_TTL_SECONDS)
            logger.info("email dev sink stored OTP for %s (testnet-10 only)", _redact_email(to_email))
        return
    raise RuntimeError("email delivery is not configured")


async def _store_otp(redis: Redis, *, scope: str, subject: str, code: str, merchant_id: str | None = None) -> None:
    payload = json.dumps({"h": _otp_hmac(scope, subject, code), "a": 0, "mid": merchant_id})
    await redis.set(_otp_redis_key(scope, subject), payload, ex=EMAIL_OTP_TTL_SECONDS)


# Atomically check one OTP attempt. Returns 1 on match (key deleted), 0 otherwise. On mismatch it counts the
# failed attempt and deletes the key once the attempt cap is reached, keeping the remaining TTL otherwise.
_VERIFY_OTP_LUA: Final = """
local raw = redis.call('GET', KEYS[1])
if not raw then
  return 0
end
local ok, data = pcall(cjson.decode, raw)
if not ok or type(data) ~= 'table' or type(data['h']) ~= 'string' then
  redis.call('DEL', KEYS[1])
  return 0
end
if data['h'] == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
local attempts = (tonumber(data['a']) or 0) + 1
if attempts >= tonumber(ARGV[2]) then
  redis.call('DEL', KEYS[1])
  return 0
end
data['a'] = attempts
local ttl = redis.call('PTTL', KEYS[1])
if ttl > 0 then
  redis.call('SET', KEYS[1], cjson.encode(data), 'PX', ttl)
else
  redis.call('SET', KEYS[1], cjson.encode(data))
end
return 0
"""

_OTP_VERIFY_ATTEMPTS: Final[int] = 20


def _otp_attempt_outcome(text: str, candidate_hash: str) -> tuple[bool, int | None]:
    """Pure decision for one attempt on a stored OTP record: (matched, next failed-attempt count or None = burn)."""
    try:
        data = json.loads(text)
        stored_hash = str(data["h"])
        attempts = int(data.get("a", 0))
    except (ValueError, KeyError, TypeError, AttributeError):
        return False, None
    if hmac.compare_digest(stored_hash, candidate_hash):
        return True, None
    attempts += 1
    if attempts >= EMAIL_OTP_MAX_ATTEMPTS:
        return False, None
    return False, attempts


async def _verify_and_burn_otp(redis: Redis, *, scope: str, subject: str, code: str) -> bool:
    """Verify one OTP attempt atomically: single use on success, burned after EMAIL_OTP_MAX_ATTEMPTS failures.

    Lua on real Redis; where scripting is unavailable (for example fakeredis without Lua support) an equivalent
    WATCHed MULTI/EXEC applies the same decision atomically, so concurrent redemptions of one code succeed once.
    """
    key = _otp_redis_key(scope, subject)
    candidate_hash = _otp_hmac(scope, subject, code)
    try:
        result = await cast("Any", redis.eval(_VERIFY_OTP_LUA, 1, key, candidate_hash, str(EMAIL_OTP_MAX_ATTEMPTS)))
        return int(result) == 1
    except ResponseError:
        pass
    async with redis.pipeline(transaction=True) as pipe:
        for _ in range(_OTP_VERIFY_ATTEMPTS):
            try:
                await pipe.watch(key)
                raw = await pipe.get(key)
                if raw is None:
                    await pipe.unwatch()  # type: ignore[no-untyped-call]
                    return False
                text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                matched, next_attempts = _otp_attempt_outcome(text, candidate_hash)
                ttl_ms = int(await pipe.pttl(key))
                pipe.multi()  # type: ignore[no-untyped-call]
                if matched or next_attempts is None:
                    pipe.delete(key)
                else:
                    data = json.loads(text)
                    data["a"] = next_attempts
                    if ttl_ms > 0:
                        pipe.set(key, json.dumps(data), px=ttl_ms)
                    else:
                        pipe.set(key, json.dumps(data))
                await pipe.execute()
            except WatchError:
                continue
            return matched
    raise RedisError("could not verify the email code: the stored code kept changing")


async def merchant_has_payout_configured(db: AsyncSession, merchant: Merchant) -> bool:
    """True when the merchant has a Kaspa address, a saved stablecoin payout profile, or a prior stablecoin
    settlement on record. Shared by the merchant profile responses and the Pay Link / POS payout guards."""
    if merchant.kaspa_address:
        return True
    profile_addr = (
        await db.execute(
            select(MerchantPayoutProfile.settlement_address).where(
                MerchantPayoutProfile.merchant_id == merchant.id,
                MerchantPayoutProfile.settlement_address.is_not(None),
            )
        )
    ).scalar_one_or_none()
    if profile_addr:
        return True
    prior = (
        await db.execute(
            select(StablecoinSettlement.id).where(StablecoinSettlement.merchant_id == merchant.id).limit(1)
        )
    ).scalar_one_or_none()
    return prior is not None


async def _merchants_by_email(session: AsyncSession, email: str) -> list[Merchant]:
    """All merchants whose email matches case-insensitively (defense in depth for legacy mixed-case emails)."""
    rows = (await session.execute(select(Merchant).where(func.lower(Merchant.email) == email.lower()))).scalars().all()
    return list(rows)


async def build_merchant_read(session: AsyncSession, merchant: Merchant) -> MerchantRead:
    profile = (
        await session.execute(select(MerchantPayoutProfile).where(MerchantPayoutProfile.merchant_id == merchant.id))
    ).scalar_one_or_none()
    passkey_count = (
        await session.execute(select(func.count(MerchantPasskey.id)).where(MerchantPasskey.merchant_id == merchant.id))
    ).scalar_one()
    has_passkey = int(passkey_count) > 0
    if profile is not None:
        payout_profile = PayoutProfileRead(
            payout_mode=cast(PayoutMode, profile.payout_mode),
            settlement_asset=cast(SettlementAssetSlug | None, profile.settlement_asset),
            settlement_address=profile.settlement_address,
            updated_at=profile.updated_at,
        )
    else:
        payout_profile = PayoutProfileRead(
            payout_mode="kas",
            settlement_asset=None,
            settlement_address=None,
            updated_at=merchant.updated_at,
        )
    payout_configured = await merchant_has_payout_configured(session, merchant)
    return MerchantRead(
        id=merchant.id,
        kaspa_address=merchant.kaspa_address,
        display_name=merchant.display_name,
        email=merchant.email,
        email_verified_at=merchant.email_verified_at,
        contact_handle=merchant.contact_handle,
        is_active=merchant.is_active,
        created_at=merchant.created_at,
        prepaid_expiry_days=merchant.prepaid_expiry_days,
        refund_basis_default=merchant.refund_basis_default,
        filing_currency=merchant.filing_currency,
        has_passkey=has_passkey,
        payout_configured=payout_configured,
        payout_profile=payout_profile,
    )


def _payout_summary_dict(merchant_read: MerchantRead) -> dict[str, Any]:
    data = merchant_read.model_dump(mode="json")
    return {
        "kaspa_address": data["kaspa_address"],
        "email": data["email"],
        "email_verified_at": data["email_verified_at"],
        "has_passkey": data["has_passkey"],
        "payout_configured": data["payout_configured"],
        "payout_profile": data["payout_profile"],
    }


# ---------------------------------------------------------------- Request/Response Schemas


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class EmailOtpRequestBody(_Strict):
    email: str = Field(min_length=3, max_length=320)
    display_name: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("email")
    @classmethod
    def _v_email(cls, v: str) -> str:
        return _normalize_email(v)

    @field_validator("display_name")
    @classmethod
    def _v_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None


class EmailOtpVerifyBody(_Strict):
    email: str = Field(min_length=3, max_length=320)
    code: str = Field(pattern=r"^[0-9]{6}$")
    display_name: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("email")
    @classmethod
    def _v_email(cls, v: str) -> str:
        return _normalize_email(v)

    @field_validator("display_name")
    @classmethod
    def _v_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None


class PasskeyRegisterVerifyBody(_Strict):
    challenge_id: str = Field(min_length=8, max_length=128)
    credential: dict[str, Any]
    label: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("label")
    @classmethod
    def _v_label(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None


class PasskeyLoginOptionsBody(_Strict):
    email: str | None = Field(default=None, min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def _v_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _normalize_email(v)


class PasskeyLoginVerifyBody(_Strict):
    challenge_id: str = Field(min_length=8, max_length=128)
    credential: dict[str, Any]


class StepUpVerifyBody(_Strict):
    method: Literal["email_otp", "passkey", "wallet"]
    code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    challenge_id: str | None = Field(default=None, min_length=8, max_length=128)
    credential: dict[str, Any] | None = None
    challenge: str | None = Field(default=None, min_length=16, max_length=512)
    signature: str | None = Field(default=None, pattern=r"^[0-9a-f]{128}$")
    pubkey_hex: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{64}|0[23][0-9a-f]{64})$")
    public_key: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{64}|0[23][0-9a-f]{64})$")

    @field_validator("signature", "pubkey_hex", "public_key", mode="before")
    @classmethod
    def _lower_hex(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v


class PayoutUpdateBody(_Strict):
    payout_mode: PayoutMode
    kaspa_address: str | None = Field(default=None, min_length=10, max_length=100)
    challenge: str | None = Field(default=None, min_length=16, max_length=512)
    signature: str | None = Field(default=None, pattern=r"^[0-9a-f]{128}$")
    pubkey_hex: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{64}|0[23][0-9a-f]{64})$")
    public_key: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{64}|0[23][0-9a-f]{64})$")
    settlement_asset: SettlementAssetSlug | None = None
    settlement_address: str | None = Field(default=None, min_length=10, max_length=128)
    step_up_token: str | None = Field(default=None, min_length=16, max_length=256)

    @field_validator("signature", "pubkey_hex", "public_key", mode="before")
    @classmethod
    def _lower_hex(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v


# ---------------------------------------------------------------- 1. Email 6-Digit OTP Auth


@router.post(
    "/auth/email/request",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_EMAIL_OTP_REQUEST_IP))],
)
async def email_otp_request(
    payload: EmailOtpRequestBody,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> JSONResponse:
    await enforce_rate_limit(
        redis,
        RATE_LIMIT_EMAIL_OTP_REQUEST_EMAIL,
        f"email:{hashlib.sha256(payload.email.encode('utf-8')).hexdigest()}",
    )
    if not _email_delivery_available():
        return _err(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "email_delivery_unavailable",
            "email delivery is currently unavailable",
        )
    matches = await _merchants_by_email(session, payload.email)
    # CRITICAL TAKEOVER DEFENSE: an existing wallet merchant with an unverified contact email
    # (email_verified_at IS NULL) must NEVER be loggable via Email OTP. Silently no-op with uniform 200.
    if any(m.email_verified_at is None for m in matches):
        return _ok({"ok": True, "message": UNIFORM_OTP_MESSAGE})
    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        await _store_otp(redis, scope="login", subject=payload.email, code=code)
        await _deliver_email(
            http_client,
            redis,
            to_email=payload.email,
            subject="Your KasGate verification code",
            text_body=f"Your KasGate 6-digit verification code is: {code}\n\nThis code expires in 10 minutes.",
            dev_sink_key=f"test_otp:{payload.email}",
            dev_sink_value=code,
        )
    except (RedisError, httpx.HTTPError, RuntimeError):
        logger.exception("failed to issue email OTP")
        return _err(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "email_delivery_unavailable",
            "email delivery is currently unavailable",
        )
    return _ok({"ok": True, "message": UNIFORM_OTP_MESSAGE})


@router.post(
    "/auth/email/verify",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_EMAIL_OTP_VERIFY_IP))],
)
async def email_otp_verify(
    payload: EmailOtpVerifyBody,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    await enforce_rate_limit(
        redis,
        RATE_LIMIT_EMAIL_OTP_VERIFY_EMAIL,
        f"email:{hashlib.sha256(payload.email.encode('utf-8')).hexdigest()}",
    )
    try:
        verified = await _verify_and_burn_otp(redis, scope="login", subject=payload.email, code=payload.code)
    except RedisError:
        logger.exception("could not verify email OTP")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "login is temporarily unavailable")
    if not verified:
        return _err(status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_code", "invalid or expired verification code")

    matches = await _merchants_by_email(session, payload.email)
    if matches:
        existing = matches[0]
        if any(m.email_verified_at is None for m in matches) or len(matches) > 1:
            return _err(status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_code", "invalid or expired verification code")
        if not existing.is_active:
            return _err(status.HTTP_403_FORBIDDEN, "merchant_disabled", "merchant account is disabled")
        try:
            session_token, expires_at = await create_session(redis, existing.id)
        except RedisError:
            logger.exception("could not store session")
            return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "login is temporarily unavailable")
        merchant_read = await build_merchant_read(session, existing)
        return _ok(
            {
                "merchant": merchant_read.model_dump(mode="json"),
                "session_token": session_token,
                "expires_at": expires_at.isoformat(),
                "is_new": False,
            }
        )

    # New walletless merchant sign-up.
    api_key = generate_api_key()
    merchant_id = uuid.uuid4()
    now = datetime.now(UTC)
    email_prefix = payload.email.split("@", 1)[0][:120] or "merchant"
    display_name = (payload.display_name or email_prefix)[:120]
    try:
        session_token, expires_at = await create_session(redis, merchant_id)
    except RedisError:
        logger.exception("could not store session")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "login is temporarily unavailable")

    merchant = Merchant(
        id=merchant_id,
        kaspa_address=None,
        display_name=display_name,
        email=payload.email,
        email_verified_at=now,
        api_key_hash=hash_api_key(api_key),
    )
    session.add(merchant)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return _err(status.HTTP_409_CONFLICT, "email_already_registered", "an account with this email already exists")
    await session.refresh(merchant)
    merchant_read = await build_merchant_read(session, merchant)
    return _ok(
        {
            "merchant": merchant_read.model_dump(mode="json"),
            "session_token": session_token,
            "expires_at": expires_at.isoformat(),
            "api_key": api_key,
            "is_new": True,
        }
    )


# ---------------------------------------------------------------- 2. Passkey (WebAuthn / FIDO2) Auth


def _reg_challenge_key(merchant_id: uuid.UUID, challenge_id: str) -> str:
    return f"kasgate:webauthn:reg:{merchant_id}:{challenge_id}"


def _login_challenge_key(challenge_id: str) -> str:
    return f"kasgate:webauthn:login:{challenge_id}"


def _stepup_passkey_challenge_key(merchant_id: uuid.UUID, challenge_id: str) -> str:
    return f"kasgate:webauthn:step_up:{merchant_id}:{challenge_id}"


@router.post("/auth/passkey/register/options", status_code=status.HTTP_200_OK)
async def passkey_register_options(
    merchant: CurrentMerchant,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    settings = get_settings()
    existing_ids = (
        (await session.execute(select(MerchantPasskey.credential_id).where(MerchantPasskey.merchant_id == merchant.id)))
        .scalars()
        .all()
    )
    exclude_credentials = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(cred_id)) for cred_id in existing_ids]
    user_name = merchant.email or merchant.kaspa_address or str(merchant.id)
    options = generate_registration_options(
        rp_id=settings.effective_webauthn_rp_id,
        rp_name=settings.webauthn_rp_name,
        user_id=merchant.id.bytes,
        user_name=user_name,
        user_display_name=merchant.display_name,
        exclude_credentials=exclude_credentials,
    )
    challenge_id = secrets.token_urlsafe(24)
    try:
        await redis.set(
            _reg_challenge_key(merchant.id, challenge_id),
            bytes_to_base64url(options.challenge),
            ex=WEBAUTHN_CHALLENGE_TTL_SECONDS,
        )
    except RedisError:
        logger.exception("could not store passkey registration challenge")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "passkey setup unavailable")
    return _ok({"challenge_id": challenge_id, "options": json.loads(options_to_json(options))})


@router.post("/auth/passkey/register/verify", status_code=status.HTTP_201_CREATED)
async def passkey_register_verify(
    payload: PasskeyRegisterVerifyBody,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    settings = get_settings()
    try:
        raw_challenge = await redis.getdel(_reg_challenge_key(merchant.id, payload.challenge_id))
    except RedisError:
        logger.exception("could not consume passkey registration challenge")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "passkey setup unavailable")
    if raw_challenge is None:
        return _err(
            status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_challenge", "passkey challenge is invalid or expired"
        )
    challenge_str = raw_challenge.decode("utf-8") if isinstance(raw_challenge, bytes) else str(raw_challenge)
    try:
        verification = verify_registration_response(
            credential=payload.credential,
            expected_challenge=base64url_to_bytes(challenge_str),
            expected_rp_id=settings.effective_webauthn_rp_id,
            expected_origin=settings.effective_webauthn_origins,
            require_user_verification=False,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        logger.warning("passkey registration verification failed: %s", exc)
        return _err(
            status.HTTP_401_UNAUTHORIZED, "passkey_verification_failed", "passkey attestation verification failed"
        )

    cred_id_b64 = bytes_to_base64url(verification.credential_id)
    passkey = MerchantPasskey(
        id=uuid.uuid4(),
        merchant_id=merchant.id,
        credential_id=cred_id_b64,
        public_key=verification.credential_public_key,
        sign_count=int(verification.sign_count),
        label=payload.label,
    )
    session.add(passkey)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return _err(status.HTTP_409_CONFLICT, "passkey_already_registered", "this passkey is already registered")
    await session.refresh(passkey)
    return _ok(
        {
            "id": str(passkey.id),
            "label": passkey.label,
            "created_at": passkey.created_at.isoformat(),
        },
        status_code=status.HTTP_201_CREATED,
    )


@router.get("/auth/passkeys", status_code=status.HTTP_200_OK)
async def list_passkeys(merchant: CurrentMerchant, session: DbSession) -> JSONResponse:
    rows = (
        (
            await session.execute(
                select(MerchantPasskey)
                .where(MerchantPasskey.merchant_id == merchant.id)
                .order_by(MerchantPasskey.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return _ok(
        {
            "passkeys": [
                {
                    "id": str(pk.id),
                    "label": pk.label,
                    "created_at": pk.created_at.isoformat(),
                    "last_used_at": pk.last_used_at.isoformat() if pk.last_used_at is not None else None,
                }
                for pk in rows
            ]
        }
    )


@router.delete("/auth/passkeys/{passkey_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_passkey(passkey_id: uuid.UUID, merchant: CurrentMerchant, session: DbSession) -> Response:
    # Serialize concurrent deletions for this merchant so two racing deletes cannot both see 2 passkeys and
    # remove the last authentication factor.
    locked = (
        await session.execute(select(Merchant).where(Merchant.id == merchant.id).with_for_update())
    ).scalar_one_or_none()
    if locked is None:
        return _err(status.HTTP_401_UNAUTHORIZED, "merchant_not_found", "merchant account not found")
    merchant = locked
    passkey = (
        await session.execute(
            select(MerchantPasskey).where(MerchantPasskey.id == passkey_id, MerchantPasskey.merchant_id == merchant.id)
        )
    ).scalar_one_or_none()
    if passkey is None:
        return _err(status.HTTP_404_NOT_FOUND, "passkey_not_found", "passkey not found")
    total = (
        await session.execute(select(func.count(MerchantPasskey.id)).where(MerchantPasskey.merchant_id == merchant.id))
    ).scalar_one()
    has_other_factor = (merchant.email_verified_at is not None) or (merchant.kaspa_address is not None)
    if int(total) <= 1 and not has_other_factor:
        return _err(
            status.HTTP_409_CONFLICT,
            "cannot_delete_last_auth_factor",
            "cannot delete your last authentication factor without a verified email or Kaspa wallet",
        )
    await session.delete(passkey)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE)


@router.post(
    "/auth/passkey/login/options",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_PASSKEY_AUTH))],
)
async def passkey_login_options(
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    payload: PasskeyLoginOptionsBody | None = None,
) -> JSONResponse:
    settings = get_settings()
    allow_credentials: list[PublicKeyCredentialDescriptor] = []
    if payload is not None and payload.email is not None:
        candidates = [
            m
            for m in await _merchants_by_email(session, payload.email)
            if m.email_verified_at is not None and m.is_active
        ]
        merchant = candidates[0] if len(candidates) == 1 else None
        if merchant is not None:
            cred_ids = (
                (
                    await session.execute(
                        select(MerchantPasskey.credential_id).where(MerchantPasskey.merchant_id == merchant.id)
                    )
                )
                .scalars()
                .all()
            )
            allow_credentials = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid)) for cid in cred_ids]
    options = generate_authentication_options(
        rp_id=settings.effective_webauthn_rp_id,
        allow_credentials=allow_credentials if allow_credentials else None,
    )
    challenge_id = secrets.token_urlsafe(24)
    try:
        await redis.set(
            _login_challenge_key(challenge_id),
            bytes_to_base64url(options.challenge),
            ex=WEBAUTHN_CHALLENGE_TTL_SECONDS,
        )
    except RedisError:
        logger.exception("could not store passkey login challenge")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "login is temporarily unavailable")
    return _ok({"challenge_id": challenge_id, "options": json.loads(options_to_json(options))})


async def _verify_passkey_assertion(
    session: AsyncSession,
    *,
    expected_challenge: bytes,
    credential: dict[str, Any],
    required_merchant_id: uuid.UUID | None = None,
    require_user_verification: bool = False,
) -> tuple[MerchantPasskey, Merchant] | JSONResponse:
    settings = get_settings()
    raw_cred_id = credential.get("id") or credential.get("rawId")
    if not isinstance(raw_cred_id, str) or not raw_cred_id:
        return _err(status.HTTP_401_UNAUTHORIZED, "passkey_verification_failed", "invalid passkey credential")
    query = (
        select(MerchantPasskey, Merchant)
        .join(Merchant, Merchant.id == MerchantPasskey.merchant_id)
        .where(MerchantPasskey.credential_id == raw_cred_id)
        .with_for_update(of=MerchantPasskey)
    )
    if required_merchant_id is not None:
        query = query.where(MerchantPasskey.merchant_id == required_merchant_id)
    row = (await session.execute(query)).one_or_none()
    if row is None:
        return _err(status.HTTP_401_UNAUTHORIZED, "passkey_verification_failed", "passkey verification failed")
    passkey, merchant = row
    stored_sign_count = int(passkey.sign_count)
    try:
        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=expected_challenge,
            expected_rp_id=settings.effective_webauthn_rp_id,
            expected_origin=settings.effective_webauthn_origins,
            credential_public_key=bytes(passkey.public_key),
            credential_current_sign_count=stored_sign_count,
            require_user_verification=require_user_verification,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        logger.warning("passkey assertion verification failed: %s", exc)
        return _err(status.HTTP_401_UNAUTHORIZED, "passkey_verification_failed", "passkey verification failed")
    new_sign_count = int(verification.new_sign_count)
    if (stored_sign_count > 0 or new_sign_count > 0) and new_sign_count <= stored_sign_count:
        return _err(status.HTTP_401_UNAUTHORIZED, "passkey_replay_detected", "passkey sign counter did not advance")
    if not merchant.is_active:
        return _err(status.HTTP_403_FORBIDDEN, "merchant_disabled", "merchant account is disabled")
    passkey.sign_count = new_sign_count
    passkey.last_used_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(merchant)
    return passkey, merchant


@router.post(
    "/auth/passkey/login/verify",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_PASSKEY_AUTH))],
)
async def passkey_login_verify(
    payload: PasskeyLoginVerifyBody,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    try:
        raw_challenge = await redis.getdel(_login_challenge_key(payload.challenge_id))
    except RedisError:
        logger.exception("could not consume passkey login challenge")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "login is temporarily unavailable")
    if raw_challenge is None:
        return _err(
            status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_challenge", "passkey challenge is invalid or expired"
        )
    challenge_str = raw_challenge.decode("utf-8") if isinstance(raw_challenge, bytes) else str(raw_challenge)
    outcome = await _verify_passkey_assertion(
        session,
        expected_challenge=base64url_to_bytes(challenge_str),
        credential=payload.credential,
    )
    if isinstance(outcome, JSONResponse):
        return outcome
    _passkey, merchant = outcome
    try:
        session_token, expires_at = await create_session(redis, merchant.id)
    except RedisError:
        logger.exception("could not store session")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "login is temporarily unavailable")
    merchant_read = await build_merchant_read(session, merchant)
    return _ok(
        {
            "merchant": merchant_read.model_dump(mode="json"),
            "session_token": session_token,
            "expires_at": expires_at.isoformat(),
        }
    )


# ---------------------------------------------------------------- 3. Step-Up Re-Auth


@router.post("/auth/step-up/email/request", status_code=status.HTTP_200_OK)
async def step_up_email_request(
    request: Request,
    merchant: CurrentMerchant,
    redis: Annotated[Redis, Depends(get_redis)],
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> JSONResponse:
    await enforce_rate_limit(redis, RATE_LIMIT_EMAIL_OTP_REQUEST_IP, rate_limit_subject(request))
    await enforce_rate_limit(redis, RATE_LIMIT_EMAIL_OTP_REQUEST_EMAIL, f"stepup:{merchant.id}")
    if merchant.email is None or merchant.email_verified_at is None:
        return _err(
            status.HTTP_400_BAD_REQUEST,
            "verified_email_required",
            "a verified email address is required for email step-up verification",
        )
    if not _email_delivery_available():
        return _err(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "email_delivery_unavailable",
            "email delivery is currently unavailable",
        )
    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        await _store_otp(redis, scope="step_up", subject=str(merchant.id), code=code, merchant_id=str(merchant.id))
        await _deliver_email(
            http_client,
            redis,
            to_email=merchant.email,
            subject="KasGate security verification code",
            text_body=(
                f"Your KasGate payout security verification code is: {code}\n\n"
                "This code expires in 10 minutes. If you did not request a payout change, ignore this message."
            ),
            dev_sink_key=f"test_stepup_otp:{merchant.email}",
            dev_sink_value=code,
        )
    except (RedisError, httpx.HTTPError, RuntimeError):
        logger.exception("failed to issue step-up email OTP")
        return _err(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "email_delivery_unavailable",
            "email delivery is currently unavailable",
        )
    return _ok({"ok": True, "message": "Verification code sent to your verified email."})


@router.post("/auth/step-up/passkey/options", status_code=status.HTTP_200_OK)
async def step_up_passkey_options(
    merchant: CurrentMerchant,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    settings = get_settings()
    cred_ids = (
        (await session.execute(select(MerchantPasskey.credential_id).where(MerchantPasskey.merchant_id == merchant.id)))
        .scalars()
        .all()
    )
    if not cred_ids:
        return _err(status.HTTP_400_BAD_REQUEST, "no_passkey_registered", "no passkey is registered for this merchant")
    options = generate_authentication_options(
        rp_id=settings.effective_webauthn_rp_id,
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid)) for cid in cred_ids],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    challenge_id = secrets.token_urlsafe(24)
    try:
        await redis.set(
            _stepup_passkey_challenge_key(merchant.id, challenge_id),
            bytes_to_base64url(options.challenge),
            ex=WEBAUTHN_CHALLENGE_TTL_SECONDS,
        )
    except RedisError:
        logger.exception("could not store step-up passkey challenge")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "step-up unavailable")
    return _ok({"challenge_id": challenge_id, "options": json.loads(options_to_json(options))})


@router.post("/auth/step-up/verify", status_code=status.HTTP_200_OK)
async def step_up_verify(
    request: Request,
    payload: StepUpVerifyBody,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    await enforce_rate_limit(redis, RATE_LIMIT_EMAIL_OTP_VERIFY_IP, rate_limit_subject(request))
    await enforce_rate_limit(redis, RATE_LIMIT_EMAIL_OTP_VERIFY_EMAIL, f"stepup_ver:{merchant.id}")

    if payload.method == "email_otp":
        if merchant.email is None or merchant.email_verified_at is None:
            return _err(
                status.HTTP_400_BAD_REQUEST,
                "verified_email_required",
                "a verified email address is required for email step-up verification",
            )
        if payload.code is None:
            return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, "code_required", "a 6-digit code is required")
        try:
            ok = await _verify_and_burn_otp(redis, scope="step_up", subject=str(merchant.id), code=payload.code)
        except RedisError:
            return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "step-up unavailable")
        if not ok:
            return _err(status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_code", "invalid or expired verification code")
    elif payload.method == "passkey":
        if payload.challenge_id is None or payload.credential is None:
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "passkey_payload_required",
                "challenge_id and credential are required for passkey step-up",
            )
        try:
            # Scope-bound: passkey step-up only ever consumes a step-up challenge issued to this merchant,
            # never a login challenge.
            raw_challenge = await redis.getdel(_stepup_passkey_challenge_key(merchant.id, payload.challenge_id))
        except RedisError:
            return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "step-up unavailable")
        if raw_challenge is None:
            return _err(
                status.HTTP_401_UNAUTHORIZED, "invalid_or_expired_challenge", "passkey challenge is invalid or expired"
            )
        challenge_str = raw_challenge.decode("utf-8") if isinstance(raw_challenge, bytes) else str(raw_challenge)
        outcome = await _verify_passkey_assertion(
            session,
            expected_challenge=base64url_to_bytes(challenge_str),
            credential=payload.credential,
            required_merchant_id=merchant.id,
            require_user_verification=True,
        )
        if isinstance(outcome, JSONResponse):
            return outcome
    else:  # wallet
        if merchant.kaspa_address is None:
            return _err(
                status.HTTP_400_BAD_REQUEST,
                "kaspa_wallet_required",
                "a linked Kaspa wallet is required for wallet step-up verification",
            )
        pub = payload.pubkey_hex or payload.public_key
        if payload.challenge is None or payload.signature is None or pub is None:
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "wallet_proof_required",
                "challenge, signature, and pubkey_hex are required for wallet step-up",
            )
        proven = await consume_wallet_proof(
            redis,
            purpose="step_up",
            address=merchant.kaspa_address,
            challenge=payload.challenge,
            public_key=pub,
            signature=payload.signature,
        )
        if not proven:
            return _err(
                status.HTTP_401_UNAUTHORIZED, "invalid_wallet_proof", "invalid or expired wallet signature proof"
            )

    token = f"kgsu_{secrets.token_urlsafe(32)}"
    expires_at = datetime.now(UTC) + timedelta(seconds=STEP_UP_TOKEN_TTL_SECONDS)
    try:
        await redis.set(
            _step_up_redis_key(token),
            json.dumps({"merchant_id": str(merchant.id), "scope": STEP_UP_SCOPE_PAYOUT_UPDATE}),
            ex=STEP_UP_TOKEN_TTL_SECONDS,
        )
    except RedisError:
        logger.exception("could not store step-up token")
        return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "step-up unavailable")
    return _ok(
        {
            "step_up_token": token,
            "expires_at": expires_at.isoformat(),
            "scope": STEP_UP_SCOPE_PAYOUT_UPDATE,
        }
    )


async def _consume_step_up_token(redis: Redis, merchant_id: uuid.UUID, token: str | None) -> bool:
    if not token:
        return False
    raw = await redis.getdel(_step_up_redis_key(token))
    if raw is None:
        return False
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return (
        isinstance(data, dict)
        and data.get("merchant_id") == str(merchant_id)
        and data.get("scope") == STEP_UP_SCOPE_PAYOUT_UPDATE
    )


# ---------------------------------------------------------------- 4. Payout Setup


@router.get("/merchants/me/payout", status_code=status.HTTP_200_OK, tags=["merchants"])
async def get_merchant_payout(merchant: CurrentMerchant, session: DbSession) -> JSONResponse:
    merchant_read = await build_merchant_read(session, merchant)
    return _ok(_payout_summary_dict(merchant_read))


@router.put("/merchants/me/payout", status_code=status.HTTP_200_OK, tags=["merchants"])
async def update_merchant_payout(
    payload: PayoutUpdateBody,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> JSONResponse:
    await enforce_rate_limit(redis, RATE_LIMIT_PAYOUT_UPDATE, f"merchant:{merchant.id}")
    settings = get_settings()

    profile = (
        await session.execute(select(MerchantPayoutProfile).where(MerchantPayoutProfile.merchant_id == merchant.id))
    ).scalar_one_or_none()

    # Validate inputs before consuming any single-use tokens.
    validated_kaspa: str | None = None
    if payload.kaspa_address is not None:
        try:
            validated_kaspa = validate_kaspa_address(payload.kaspa_address)
        except ValueError as exc:
            return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_kaspa_address", str(exc))

    validated_settlement_asset: SettlementAssetSlug | None = None
    validated_settlement_address: str | None = None
    if payload.payout_mode == "stablecoin":
        if payload.settlement_asset is None or payload.settlement_address is None:
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "settlement_target_required",
                "settlement_asset and settlement_address are required for stablecoin payout mode",
            )
        asset_name, chain_name = _SETTLEMENT_SLUG_MAP[payload.settlement_asset]
        try:
            target = validate_settlement_address(
                asset_name, chain_name, payload.settlement_address, network=settings.kaspa_network
            )
        except SettlementAddressError as exc:
            return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.code, exc.message)
        validated_settlement_asset = payload.settlement_asset
        validated_settlement_address = target.address
    else:
        if validated_kaspa is None and merchant.kaspa_address is None:
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "kaspa_address_required",
                "kaspa_address is required when setting payout_mode to kas",
            )
        if payload.settlement_asset is not None or payload.settlement_address is not None:
            if payload.settlement_asset is None or payload.settlement_address is None:
                return _err(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "settlement_target_required",
                    "settlement_asset and settlement_address must be provided together",
                )
            asset_name, chain_name = _SETTLEMENT_SLUG_MAP[payload.settlement_asset]
            try:
                target = validate_settlement_address(
                    asset_name, chain_name, payload.settlement_address, network=settings.kaspa_network
                )
            except SettlementAddressError as exc:
                return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.code, exc.message)
            validated_settlement_asset = payload.settlement_asset
            validated_settlement_address = target.address

    # Lock the merchant row so concurrent payout updates are serialized.
    locked = (
        await session.execute(
            select(Merchant)
            .where(Merchant.id == merchant.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None:
        return _err(status.HTTP_401_UNAUTHORIZED, "merchant_not_found", "merchant account not found")
    merchant = locked
    profile = (
        await session.execute(select(MerchantPayoutProfile).where(MerchantPayoutProfile.merchant_id == merchant.id))
    ).scalar_one_or_none()

    changing_kaspa = (
        merchant.kaspa_address is not None
        and validated_kaspa is not None
        and validated_kaspa.lower() != merchant.kaspa_address.lower()
    )
    adding_kaspa = merchant.kaspa_address is None and validated_kaspa is not None
    current_settlement_asset = profile.settlement_asset if profile is not None else None
    current_settlement_address = profile.settlement_address if profile is not None else None
    changing_stablecoin = (
        current_settlement_address is not None
        and validated_settlement_address is not None
        and (
            validated_settlement_address != current_settlement_address
            or validated_settlement_asset != current_settlement_asset
        )
    )
    adding_stablecoin = current_settlement_address is None and validated_settlement_address is not None
    current_mode = profile.payout_mode if profile is not None else "kas"
    changing_mode = profile is not None and payload.payout_mode != current_mode
    mutates_payout = adding_kaspa or changing_kaspa or adding_stablecoin or changing_stablecoin or changing_mode
    already_has_live_payout = await merchant_has_payout_configured(session, merchant)
    requires_step_up = already_has_live_payout and mutates_payout

    # Adding or changing a Kaspa address requires wallet ownership signature proof + uniqueness check.
    # The cheap checks (proof present, not registered elsewhere) run BEFORE the single-use step-up token is
    # consumed, so a malformed request never burns the merchant's token.
    kaspa_proof_pub: str | None = None
    if (adding_kaspa or changing_kaspa) and validated_kaspa is not None:
        kaspa_proof_pub = payload.pubkey_hex or payload.public_key
        if payload.challenge is None or payload.signature is None or kaspa_proof_pub is None:
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "wallet_proof_required",
                "challenge, signature, and pubkey_hex are required to link a Kaspa payout address",
            )
        owner = (
            await session.execute(
                select(Merchant.id).where(Merchant.kaspa_address == validated_kaspa, Merchant.id != merchant.id)
            )
        ).scalar_one_or_none()
        if owner is not None:
            return _err(
                status.HTTP_409_CONFLICT,
                "kaspa_address_already_registered",
                "this Kaspa address is already registered to another merchant",
            )

    # A merchant that already has a live payout (Kaspa address, saved stablecoin payout, or a prior stablecoin
    # settlement) must pass step-up re-auth before ANY payout field changes. Only an unconfigured merchant may
    # set its initial payout without step-up.
    if requires_step_up:
        try:
            step_up_ok = await _consume_step_up_token(redis, merchant.id, payload.step_up_token)
        except RedisError:
            return _err(status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable", "payout update unavailable")
        if not step_up_ok:
            await session.rollback()
            return _err(
                status.HTTP_403_FORBIDDEN,
                "step_up_required",
                "changing payout settings on an account that already has a live payout requires a valid "
                "single-use step_up_token",
            )

    if (adding_kaspa or changing_kaspa) and validated_kaspa is not None and kaspa_proof_pub is not None:
        if payload.challenge is None or payload.signature is None:
            await session.rollback()
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "wallet_proof_required",
                "challenge, signature, and pubkey_hex are required to link a Kaspa payout address",
            )
        proven = await consume_wallet_proof(
            redis,
            purpose="payout_link",
            address=validated_kaspa,
            challenge=payload.challenge,
            public_key=kaspa_proof_pub,
            signature=payload.signature,
        )
        if not proven:
            await session.rollback()
            return _err(
                status.HTTP_401_UNAUTHORIZED,
                "invalid_wallet_proof",
                "invalid or expired Kaspa wallet ownership signature",
            )
        merchant.kaspa_address = validated_kaspa

    now = datetime.now(UTC)
    if profile is None:
        profile = MerchantPayoutProfile(
            id=uuid.uuid4(),
            merchant_id=merchant.id,
            payout_mode=payload.payout_mode,
            settlement_asset=validated_settlement_asset,
            settlement_address=validated_settlement_address,
            updated_at=now,
        )
        session.add(profile)
    else:
        profile.payout_mode = payload.payout_mode
        if validated_settlement_asset is not None and validated_settlement_address is not None:
            profile.settlement_asset = validated_settlement_asset
            profile.settlement_address = validated_settlement_address
        profile.updated_at = now

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return _err(
            status.HTTP_409_CONFLICT,
            "kaspa_address_already_registered",
            "this Kaspa address is already registered to another merchant",
        )
    await session.refresh(merchant)

    # Send security notice email on a live payout change when verified email + Resend are configured.
    if (
        requires_step_up
        and merchant.email is not None
        and merchant.email_verified_at is not None
        and settings.resend_api_key is not None
    ):
        try:
            await _deliver_email(
                http_client,
                redis,
                to_email=merchant.email,
                subject="KasGate security notice: payout address updated",
                text_body=(
                    "Your KasGate merchant payout address was just updated.\n\n"
                    f"Active payout mode: {payload.payout_mode}\n"
                    "If you did not authorize this change, rotate your API key and review your account immediately."
                ),
            )
        except Exception:
            logger.warning("failed to send payout change security notice email", exc_info=True)

    merchant_read = await build_merchant_read(session, merchant)
    return _ok(_payout_summary_dict(merchant_read))
