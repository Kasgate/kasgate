"""KasGate Pay Counter Mode POS (/v1/pos/*) with read-only staff PIN isolation.

Owner-authenticated staff PIN management (Authorization: Bearer kg_<api key> or kgs_<session>):

* POST   /v1/pos/pins           create a staff PIN (salted scrypt hash, never stored or returned in plaintext)
* GET    /v1/pos/pins           list this merchant's staff PINs
* DELETE /v1/pos/pins/{pin_id}  deactivate a staff PIN and immediately revoke all its active Redis tokens

Public unlock & scoped staff POS endpoints (Authorization: Bearer kgpos_... or X-KasGate-POS-Token):

* POST /v1/pos/unlock                unlock counter mode with merchant_id + staff PIN (5 fails / 15m rate limit)
* POST /v1/pos/lock                  immediately revoke the active POS token
* POST /v1/pos/charges               create a live KasGate Pay checkout session (PaySessionV2)
* GET  /v1/pos/charges/{session_id}  poll one checkout session scoped to the token's merchant
* GET  /v1/pos/receipts/today        read-only list of today's (UTC) orders for the token's merchant

Privilege-escalation gate (PosTokenIsolationMiddleware):
Any request presenting a kgpos_* Bearer token or X-KasGate-POS-Token header to any route outside the
explicitly allowed staff POS routes is rejected with HTTP 403 {"error": "pos_token_forbidden", ...}.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final, cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError, WatchError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import get_settings
from app.deps import get_redis, get_sessionmaker
from app.models import Merchant, PayOrder, PosStaffPin
from app.pay_checkout import (
    _SESSION_ID_RE,
    LINK_SESSION_CONTEXT,
    CreateSessionRequest,
    LinkSessionContext,
    PayApiError,
    PayerLookup,
    VerifyPayL1Settlement,
    _load_session,
    _maybe_auto_confirm_kas_session,
    _maybe_emit_expired,
    _not_found,
    _overlay_stablecoin,
    _parse_body,
    _require_pay_network,
    _session_response,
    create_session,
    display_state,
    get_l1_verifier,
    get_pay_engine,
    get_pay_network,
    get_payer_lookup,
    get_payout_routers,
    get_settlement_validator,
)
from app.pay_links import _stablecoin_payout
from app.pay_orders import LineItem, kas_str, usd_str
from app.pay_router import PayoutRouter
from app.security import client_ip, get_current_merchant
from app.walletless_auth import merchant_has_payout_configured

logger = logging.getLogger("kasgate.pay.pos")

NO_STORE: Final = {"Cache-Control": "no-store"}
POS_TOKEN_PREFIX: Final = "kgpos_"  # noqa: S105
POS_TOKEN_HEADER: Final = "x-kasgate-pos-token"  # noqa: S105
POS_TOKEN_KEY_PREFIX: Final = "kasgate:pos:token:"  # noqa: S105
POS_PIN_INDEX_PREFIX: Final = "kasgate:pos:pin_tokens:"
POS_UNLOCK_FAIL_PREFIX: Final = "kasgate:pos:unlock:fail:"
POS_TOKEN_TTL_SECONDS: Final = 8 * 3600
POS_PIN_MAX_ACTIVE: Final = 50
POS_UNLOCK_MAX_FAILS: Final = 5
POS_UNLOCK_WINDOW_SECONDS: Final = 15 * 60
POS_REVOKE_ATTEMPTS: Final = 8
POS_RECEIPTS_LIMIT: Final = 200

_SCRYPT_N: Final = 16384
_SCRYPT_R: Final = 8
_SCRYPT_P: Final = 1
_SCRYPT_DKLEN: Final = 32
_SCRYPT_SALT_BYTES: Final = 16
_SCRYPT_MAXMEM: Final = 32 * 1024 * 1024

_PIN_DIGITS_RE: Final = re.compile(r"^[0-9]{4,8}$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UUID_RE: Final = re.compile(r"^[0-9a-fA-F-]{36}$")
_AMOUNT_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,2})?$")
_POS_CHARGE_PATH_RE: Final = re.compile(r"^/v1/pos/charges/[^/]+$")

_ASCENDING_RUN: Final = "01234567890123456789"
_DESCENDING_RUN: Final = "98765432109876543210"
_TRIVIAL_PINS: Final = frozenset(
    {
        "0007",
        "0852",
        "1004",
        "1020",
        "1357",
        "1379",
        "1984",
        "1999",
        "2000",
        "2020",
        "2024",
        "2025",
        "2026",
        "2468",
        "2580",
        "111222",
        "123123",
        "258000",
    }
)
_SUPPORTED_SETTLEMENT_ASSETS: Final = ("KAS", "USDC", "USDT")

router = APIRouter(prefix="/v1/pos", tags=["pos"])


def _json(content: Any, status_code: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    merged = dict(NO_STORE)
    if headers:
        merged.update(headers)
    return JSONResponse(status_code=status_code, content=content, headers=merged)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _text(value: bytes | str) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _parse_uuid(value: str) -> uuid.UUID | None:
    if not _UUID_RE.fullmatch(value):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


# ---------------------------------------------------------------- PIN hashing & validation


def hash_pos_pin(pin: str) -> str:
    """Derive a salted scrypt hash for a staff PIN. Never logs or returns the plaintext."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        pin.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


_DUMMY_PIN_HASH: Final = hash_pos_pin("73915")


def pos_pin_lookup_hash(merchant_id: uuid.UUID | str, pin: str) -> str:
    """Hex HMAC-SHA256 of the merchant-scoped PIN, keyed by the gateway server secret (ENCRYPTION_KEY).

    A deterministic keyed lookup lets unlock find the one candidate PIN with a single indexed query and verify it
    with exactly one scrypt, independent of how many PINs the merchant has. The key never leaves the server, so the
    stored value does not reveal the PIN to anyone holding only the database.
    """
    key = get_settings().encryption_key.encode("utf-8")
    message = f"pos-pin:{merchant_id}:{pin}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_pos_pin(pin: str, pin_hash: str) -> bool:
    """Constant-time scrypt PIN verification."""
    parts = pin_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    # Only hashes produced by hash_pos_pin are accepted: exact scrypt parameters and sizes, so a stored hash with
    # inflated parameters can never turn verification into a memory/CPU sink.
    if (n, r, p) != (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P):
        return False
    if len(salt) != _SCRYPT_SALT_BYTES or len(expected) != _SCRYPT_DKLEN:
        return False
    derived = hashlib.scrypt(
        pin.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=_SCRYPT_MAXMEM,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def _validate_label(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 80 or _CONTROL_RE.search(cleaned):
        raise PayApiError(422, "invalid_label", "label must be 1 to 80 printable characters")
    return cleaned


def _validate_pin(raw: str) -> str:
    if not _PIN_DIGITS_RE.fullmatch(raw):
        raise PayApiError(422, "invalid_pin", "pin must be 4 to 8 numeric digits")
    if len(set(raw)) == 1:
        raise PayApiError(422, "weak_pin", "pin cannot consist of a single repeated digit")
    if raw in _ASCENDING_RUN or raw in _DESCENDING_RUN:
        raise PayApiError(422, "weak_pin", "pin cannot be a sequential run of digits")
    if len(raw) % 2 == 0 and raw == raw[:2] * (len(raw) // 2):
        raise PayApiError(422, "weak_pin", "pin cannot be a repeated 2-digit pattern")
    if len(raw) == 4 and raw[0] == raw[1] and raw[2] == raw[3]:
        raise PayApiError(422, "weak_pin", "pin is too predictable; choose a stronger PIN")
    if raw in _TRIVIAL_PINS:
        raise PayApiError(422, "weak_pin", "pin is too common; choose a stronger PIN")
    return raw


def _pin_exists() -> PayApiError:
    return PayApiError(
        409,
        "pos_pin_already_exists",
        "an active staff PIN with those digits already exists for this merchant",
    )


def _pin_payload(pin: PosStaffPin) -> dict[str, Any]:
    return {
        "id": str(pin.id),
        "label": pin.label,
        "is_active": pin.is_active,
        "last_used_at": _iso(pin.last_used_at),
        "created_at": _iso(pin.created_at),
    }


# ---------------------------------------------------------------- Redis token store


def pos_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def pos_token_key(digest: str) -> str:
    return f"{POS_TOKEN_KEY_PREFIX}{digest}"


def pos_pin_index_key(pin_id: uuid.UUID | str) -> str:
    return f"{POS_PIN_INDEX_PREFIX}{pin_id}"


def _unlock_fail_key(ip: str, merchant_id: str) -> str:
    return f"{POS_UNLOCK_FAIL_PREFIX}{ip}:{merchant_id.strip().lower()}"


# Atomically count this unlock attempt in the (ip, merchant_id) window and report (count, ttl seconds).
_RESERVE_UNLOCK_LUA: Final = """
local count = redis.call('INCR', KEYS[1])
local ttl = redis.call('TTL', KEYS[1])
if count == 1 or ttl < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
  ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


async def reserve_unlock_attempt(redis: Redis, key: str) -> tuple[int, int]:
    """Reserve one unlock attempt BEFORE the PIN is checked; return (attempts in window, seconds until reset).

    Lua on real Redis; where scripting is unavailable (for example fakeredis without Lua support) an equivalent
    WATCHed MULTI/EXEC keeps the reservation atomic, so concurrent requests can never all pass a stale count.
    """
    try:
        result = await cast("Any", redis.eval(_RESERVE_UNLOCK_LUA, 1, key, str(POS_UNLOCK_WINDOW_SECONDS)))
        return int(result[0]), int(result[1])
    except ResponseError:
        pass
    async with redis.pipeline(transaction=True) as pipe:
        for _ in range(POS_REVOKE_ATTEMPTS * 4):
            try:
                await pipe.watch(key)
                raw = await pipe.get(key)
                ttl = int(await pipe.ttl(key))
                count = (int(_text(raw)) if raw is not None else 0) + 1
                reset = raw is None or ttl < 0
                pipe.multi()  # type: ignore[no-untyped-call]
                pipe.incr(key)
                if reset:
                    pipe.expire(key, POS_UNLOCK_WINDOW_SECONDS)
                await pipe.execute()
            except WatchError:
                continue
            return count, POS_UNLOCK_WINDOW_SECONDS if reset else ttl
    raise RedisError("could not reserve a POS unlock attempt: the counter kept changing")


async def issue_pos_token(
    redis: Redis, merchant_id: uuid.UUID, pin_id: uuid.UUID, pin_label: str
) -> tuple[str, datetime]:
    """Create an opaque kgpos_ token in Redis and index its digest under pin_id for instant revocation."""
    token = f"{POS_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    digest = pos_token_digest(token)
    payload = json.dumps(
        {"merchant_id": str(merchant_id), "pin_id": str(pin_id), "pin_label": pin_label},
        separators=(",", ":"),
    )
    index = pos_pin_index_key(pin_id)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(pos_token_key(digest), payload, ex=POS_TOKEN_TTL_SECONDS)
        pipe.sadd(index, digest)
        pipe.expire(index, POS_TOKEN_TTL_SECONDS)
        await pipe.execute()
    return token, _now() + timedelta(seconds=POS_TOKEN_TTL_SECONDS)


async def revoke_pos_token(redis: Redis, token: str, pin_id: uuid.UUID | str) -> None:
    digest = pos_token_digest(token)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.delete(pos_token_key(digest))
        pipe.srem(pos_pin_index_key(pin_id), digest)
        await pipe.execute()


async def revoke_pin_tokens(redis: Redis, pin_id: uuid.UUID | str) -> int:
    """Immediately revoke every active kgpos_ token issued by pin_id (WATCHed MULTI/EXEC)."""
    index = pos_pin_index_key(pin_id)
    async with redis.pipeline(transaction=True) as pipe:
        for _ in range(POS_REVOKE_ATTEMPTS):
            try:
                await pipe.watch(index)
                members = [_text(m) for m in await cast(Awaitable[set[Any]], pipe.smembers(index))]
                pipe.multi()  # type: ignore[no-untyped-call]
                for digest in members:
                    pipe.delete(pos_token_key(digest))
                pipe.delete(index)
                results = await pipe.execute()
            except WatchError:
                continue
            return sum(int(count) for count in results[:-1])
    raise RedisError("could not revoke POS tokens: pin token index kept changing")


# ---------------------------------------------------------------- Privilege-escalation gate (403)


def _extract_bearer_from_header(raw_auth: str | None) -> str | None:
    if not raw_auth:
        return None
    parts = raw_auth.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _is_allowed_pos_token_route(method: str, path: str) -> bool:
    if method == "OPTIONS":
        return True
    if method == "POST" and path in ("/v1/pos/lock", "/v1/pos/charges"):
        return True
    if method == "GET" and path == "/v1/pos/receipts/today":
        return True
    return method == "GET" and _POS_CHARGE_PATH_RE.fullmatch(path) is not None


class PosTokenIsolationMiddleware:
    """Hard privilege-escalation gate: any request carrying a kgpos_* Bearer token or X-KasGate-POS-Token
    header to ANY route outside the strictly allowed counter-mode POS endpoints receives HTTP 403
    {"error": "pos_token_forbidden", ...}, never 200 and never 401."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            has_pos_header = False
            has_pos_bearer = False
            for raw_name, raw_value in scope.get("headers", ()):
                name = raw_name.lower()
                if name == b"x-kasgate-pos-token":
                    has_pos_header = True
                elif name == b"authorization":
                    bearer = _extract_bearer_from_header(raw_value.decode("latin-1"))
                    if bearer is not None and bearer.startswith(POS_TOKEN_PREFIX):
                        has_pos_bearer = True
            if has_pos_header or has_pos_bearer:
                method = str(scope.get("method", "")).upper()
                path = str(scope.get("path", ""))
                if not _is_allowed_pos_token_route(method, path):
                    response = _json(
                        {
                            "error": "pos_token_forbidden",
                            "message": "POS staff tokens may only access counter-mode POS endpoints",
                        },
                        status_code=403,
                    )
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------- Scoped POS token auth


@dataclass(frozen=True)
class PosAuthContext:
    token: str
    merchant: Merchant
    pin: PosStaffPin


def _extract_pos_token(request: Request) -> str:
    header_tok = request.headers.get(POS_TOKEN_HEADER)
    bearer_tok = _extract_bearer_from_header(request.headers.get("authorization"))
    if header_tok is not None:
        header_tok = header_tok.strip()
    if header_tok and bearer_tok and header_tok != bearer_tok:
        raise PayApiError(401, "invalid_pos_token", "conflicting POS token headers")
    token = header_tok or bearer_tok
    if not token or not token.startswith(POS_TOKEN_PREFIX) or not token.isascii() or not (16 <= len(token) <= 256):
        raise PayApiError(401, "invalid_pos_token", "missing or invalid POS staff token")
    return token


async def _require_pos_session(
    request: Request,
    redis: Redis,
    maker: async_sessionmaker[AsyncSession],
) -> PosAuthContext:
    token = _extract_pos_token(request)
    digest = pos_token_digest(token)
    try:
        raw = await redis.get(pos_token_key(digest))
    except RedisError:
        raise PayApiError(503, "service_unavailable", "POS session store unavailable; retry") from None
    if raw is None:
        raise PayApiError(401, "invalid_pos_token", "POS staff token is invalid or expired")
    try:
        data = json.loads(_text(raw))
        merchant_id = uuid.UUID(str(data["merchant_id"]))
        pin_id = uuid.UUID(str(data["pin_id"]))
    except (ValueError, KeyError, TypeError):
        raise PayApiError(401, "invalid_pos_token", "POS staff token is invalid or expired") from None
    try:
        async with maker() as db:
            pin = await db.get(PosStaffPin, pin_id)
            merchant = await db.get(Merchant, merchant_id)
    except (SQLAlchemyError, OSError):
        raise PayApiError(503, "service_unavailable", "POS service unavailable; retry") from None
    if pin is None or merchant is None or pin.merchant_id != merchant.id or not pin.is_active or not merchant.is_active:
        try:
            await revoke_pos_token(redis, token, pin_id)
        except RedisError:
            logger.warning("could not clean up stale POS token for pin %s", pin_id)
        raise PayApiError(401, "invalid_pos_token", "POS staff token is no longer active")
    return PosAuthContext(token=token, merchant=merchant, pin=pin)


# ---------------------------------------------------------------- Request schemas


class CreatePosPinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    label: str = Field(min_length=1, max_length=80)
    pin: str = Field(min_length=1, max_length=32)


class UnlockPosRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    merchant_id: str = Field(min_length=1, max_length=64)
    pin: str = Field(min_length=1, max_length=32)


class CreatePosChargeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    fiat_amount: str | int | float | Decimal
    fiat_currency: str = "USD"
    settlement_asset: str = "KAS"
    item_label: str | None = None
    buyer_refund_address: str | None = None

    @field_validator("fiat_amount", mode="before")
    @classmethod
    def _reject_bool_amount(cls, value: object) -> object:
        # JSON true/false must not be coerced to 1/0 (a $1.00 / $0.00 charge).
        if isinstance(value, bool):
            raise ValueError("fiat_amount must be a number or decimal string, not a boolean")
        return value


def _parse_fiat_amount(raw: str | int | float | Decimal) -> Decimal:
    if isinstance(raw, bool):
        raise PayApiError(422, "invalid_amount", "fiat_amount must be a positive USD amount")
    text = raw.strip() if isinstance(raw, str) else str(raw)
    if not _AMOUNT_RE.fullmatch(text):
        raise PayApiError(422, "invalid_amount", "fiat_amount must be a positive USD amount with at most 2 decimals")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise PayApiError(422, "invalid_amount", "fiat_amount must be a valid decimal") from None
    if amount <= 0:
        raise PayApiError(422, "invalid_amount", "fiat_amount must be greater than 0")
    return amount.quantize(Decimal("0.01"))


def _parse_item_label(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise PayApiError(422, "invalid_item_label", "item_label must be a string")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > 120 or _CONTROL_RE.search(cleaned):
        raise PayApiError(422, "invalid_item_label", "item_label must be at most 120 printable characters")
    return cleaned


async def _merchant_supported_assets(db: AsyncSession, merchant_id: uuid.UUID) -> list[str]:
    assets = ["KAS"]
    for asset in ("USDC", "USDT"):
        if await _stablecoin_payout(db, merchant_id, asset) is not None:
            assets.append(asset)
    return assets


# ---------------------------------------------------------------- Owner PIN CRUD


@router.post("/pins", status_code=201, summary="Create a counter-mode POS staff PIN")
async def create_pos_pin(
    request: Request,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        body = await _parse_body(request, CreatePosPinRequest)
        label = _validate_label(body.label)
        pin = _validate_pin(body.pin)
        lookup = pos_pin_lookup_hash(merchant.id, pin)
        try:
            async with maker() as db:
                active_count = (
                    await db.execute(
                        select(func.count())
                        .select_from(PosStaffPin)
                        .where(
                            PosStaffPin.merchant_id == merchant.id,
                            PosStaffPin.is_active.is_(True),
                        )
                    )
                ).scalar_one()
                if active_count >= POS_PIN_MAX_ACTIVE:
                    raise PayApiError(
                        409,
                        "pos_pin_limit_reached",
                        f"merchant has reached the maximum of {POS_PIN_MAX_ACTIVE} active POS staff PINs",
                    )
                duplicate = (
                    await db.execute(
                        select(PosStaffPin.id).where(
                            PosStaffPin.merchant_id == merchant.id,
                            PosStaffPin.pin_lookup_hash == lookup,
                            PosStaffPin.is_active.is_(True),
                        )
                    )
                ).first()
                if duplicate is not None:
                    raise _pin_exists()
                row = PosStaffPin(
                    merchant_id=merchant.id,
                    label=label,
                    pin_hash=hash_pos_pin(pin),
                    pin_lookup_hash=lookup,
                    is_active=True,
                )
                db.add(row)
                try:
                    await db.commit()
                except IntegrityError:
                    # The partial unique index (merchant_id, pin_lookup_hash) WHERE is_active caught a concurrent
                    # duplicate that the pre-check could not see.
                    await db.rollback()
                    raise _pin_exists() from None
                await db.refresh(row)
                return _json(_pin_payload(row), status_code=201)
        except PayApiError:
            raise
        except (SQLAlchemyError, OSError):
            return PayApiError(503, "service_unavailable", "POS PIN service unavailable; retry").response()
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "POS PIN service unavailable; retry").response()


@router.get("/pins", summary="List this merchant's counter-mode POS staff PINs")
async def list_pos_pins(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        async with maker() as db:
            rows = (
                (
                    await db.execute(
                        select(PosStaffPin)
                        .where(PosStaffPin.merchant_id == merchant.id)
                        .order_by(PosStaffPin.created_at.desc())
                    )
                )
                .scalars()
                .all()
            )
            return _json({"pins": [_pin_payload(row) for row in rows]})
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "POS PIN service unavailable; retry").response()


@router.delete("/pins/{pin_id}", summary="Deactivate a POS staff PIN and revoke its active tokens")
async def delete_pos_pin(
    pin_id: str,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    parsed_id = _parse_uuid(pin_id)
    if parsed_id is None:
        return PayApiError(404, "pos_pin_not_found", "no such POS staff PIN").response()
    try:
        async with maker() as db:
            row = (
                await db.execute(
                    select(PosStaffPin).where(
                        PosStaffPin.id == parsed_id,
                        PosStaffPin.merchant_id == merchant.id,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return PayApiError(404, "pos_pin_not_found", "no such POS staff PIN").response()
            row.is_active = False
            await db.commit()
            await db.refresh(row)
            payload = _pin_payload(row)
        await revoke_pin_tokens(redis, parsed_id)
        return _json(payload)
    except (SQLAlchemyError, RedisError, OSError):
        return PayApiError(503, "service_unavailable", "POS PIN service unavailable; retry").response()


# ---------------------------------------------------------------- Public unlock & lock


@router.post("/unlock", summary="Unlock counter-mode POS with a merchant ID and staff PIN")
async def unlock_pos(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        body = await _parse_body(request, UnlockPosRequest)
        ip = client_ip(request)
        fail_key = _unlock_fail_key(ip, body.merchant_id)
        # Every attempt is reserved atomically before any PIN work; the 6th and later attempts in the window are
        # refused without touching the database. A Redis failure here fails closed (503).
        try:
            attempts, ttl = await reserve_unlock_attempt(redis, fail_key)
        except (RedisError, OSError, ValueError):
            return PayApiError(503, "service_unavailable", "POS unlock unavailable; retry").response()
        if attempts > POS_UNLOCK_MAX_FAILS:
            retry_after = str(max(1, ttl if ttl > 0 else POS_UNLOCK_WINDOW_SECONDS))
            return _json(
                {
                    "error": "rate_limited",
                    "message": "too many failed POS unlock attempts; try again later",
                },
                status_code=429,
                headers={"Retry-After": retry_after},
            )

        merchant_uuid = _parse_uuid(body.merchant_id.strip())
        matched_pin: PosStaffPin | None = None
        merchant: Merchant | None = None
        supported_assets: list[str] = ["KAS"]

        async with maker() as db:
            if merchant_uuid is not None:
                merchant = await db.get(Merchant, merchant_uuid)
            candidate: PosStaffPin | None = None
            if merchant is not None and merchant.is_active:
                # The partial unique index guarantees at most one active row for (merchant_id, pin_lookup_hash).
                candidate = (
                    await db.execute(
                        select(PosStaffPin).where(
                            PosStaffPin.merchant_id == merchant.id,
                            PosStaffPin.pin_lookup_hash == pos_pin_lookup_hash(merchant.id, body.pin),
                            PosStaffPin.is_active.is_(True),
                        )
                    )
                ).scalar_one_or_none()
            # Exactly one scrypt per unlock, whether the merchant is unknown/inactive, the PIN is wrong, or it matches.
            if candidate is not None:
                if verify_pos_pin(body.pin, candidate.pin_hash):
                    matched_pin = candidate
            else:
                verify_pos_pin(body.pin, _DUMMY_PIN_HASH)

            if merchant is None or not merchant.is_active or matched_pin is None:
                return PayApiError(401, "invalid_pos_credentials", "invalid merchant or staff PIN").response()

            matched_pin.last_used_at = _now()
            supported_assets = await _merchant_supported_assets(db, merchant.id)
            merchant_id_str = str(merchant.id)
            merchant_name = merchant.display_name
            pin_id = matched_pin.id
            pin_label = matched_pin.label
            await db.commit()

        token, expires_at = await issue_pos_token(redis, uuid.UUID(merchant_id_str), pin_id, pin_label)
        try:
            await redis.delete(fail_key)
        except RedisError:
            logger.warning("could not clear POS unlock failure counter")

        return _json(
            {
                "pos_token": token,
                "expires_at": _iso(expires_at),
                "merchant_id": merchant_id_str,
                "merchant_name": merchant_name,
                "pin_label": pin_label,
                "default_settlement_asset": "KAS",
                "supported_assets": supported_assets,
            }
        )
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, RedisError, OSError):
        return PayApiError(503, "service_unavailable", "POS unlock unavailable; retry").response()


@router.post("/lock", summary="Lock counter-mode POS and revoke the active staff token")
async def lock_pos(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        pos = await _require_pos_session(request, redis, maker)
        await revoke_pos_token(redis, pos.token, pos.pin.id)
        return _json({"locked": True})
    except PayApiError as exc:
        return exc.response()
    except RedisError:
        return PayApiError(503, "service_unavailable", "POS session store unavailable; retry").response()


# ---------------------------------------------------------------- Scoped staff POS endpoints


@router.post("/charges", status_code=201, summary="Create a counter-mode POS charge (PaySessionV2)")
async def create_pos_charge(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        pos = await _require_pos_session(request, redis, maker)
        body = await _parse_body(request, CreatePosChargeRequest)
        amount = _parse_fiat_amount(body.fiat_amount)
        from app.fiat_fx import FILING_CURRENCIES

        currency = body.fiat_currency.strip().upper()
        if currency not in FILING_CURRENCIES:
            raise PayApiError(
                422,
                "unsupported_currency",
                "fiat_currency must be one of " + ", ".join(FILING_CURRENCIES),
            )
        if currency == "JPY" and amount != amount.to_integral_value():
            raise PayApiError(422, "invalid_amount", "JPY amounts must be whole numbers")
        asset = body.settlement_asset.strip().upper()
        if asset not in _SUPPORTED_SETTLEMENT_ASSETS:
            raise PayApiError(422, "unsupported_asset", "settlement_asset must be KAS, USDC, or USDT")
        item_label = _parse_item_label(body.item_label)

        async with maker() as db:
            has_payout = await merchant_has_payout_configured(db, pos.merchant)
            if not has_payout:
                raise PayApiError(
                    409,
                    "payout_not_configured",
                    "configure a Kaspa or stablecoin payout address before creating POS charges",
                )
            if asset == "KAS":
                if pos.merchant.kaspa_address is None:
                    raise PayApiError(
                        409,
                        "kaspa_payout_required",
                        "a Kaspa payout address is required for Direct KAS POS charges",
                    )
                chain, address = "kaspa", pos.merchant.kaspa_address
            else:
                payout = await _stablecoin_payout(db, pos.merchant.id, asset)
                if payout is None:
                    raise PayApiError(
                        409,
                        "stablecoin_payout_address_unavailable",
                        "this merchant has no live stablecoin payout address on record for this asset yet",
                    )
                chain, address = payout

        amount_str = usd_str(amount)
        session_body: dict[str, Any] = {
            "merchant_id": str(pos.merchant.id),
            "item_name": item_label or "Counter charge",
            "settlement_asset": asset,
            "settlement_chain": chain,
            "settlement_address": address,
            "order_id": f"pos-{secrets.token_hex(6)}",
        }
        if currency == "USD":
            session_body["amount_usd"] = amount_str
            if item_label is not None:
                session_body["line_items"] = [LineItem(name=item_label, unit_usd=amount_str, quantity=1).model_dump()]
        else:
            from app.fiat_fx import fiat_str

            session_body["fiat_amount"] = fiat_str(amount, currency)
            session_body["fiat_currency"] = currency
        if body.buyer_refund_address is not None:
            session_body["buyer_refund_address"] = body.buyer_refund_address
        try:
            session_request = CreateSessionRequest.model_validate(session_body)
        except ValidationError:
            raise PayApiError(422, "invalid_request", "could not open POS checkout session") from None
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "POS service unavailable; retry").response()

    ctx_token = LINK_SESSION_CONTEXT.set(
        LinkSessionContext(body=session_request, pay_link_id=None, trusted_merchant=True)
    )
    try:
        return await create_session(
            request,
            redis,
            get_pay_network(),
            request.app.state.oracle,
            get_settlement_validator(),
            maker,
            getattr(request.app.state, "engine", None),
        )
    finally:
        LINK_SESSION_CONTEXT.reset(ctx_token)


@router.get("/charges/{session_id}", summary="Get one counter-mode POS charge (PaySessionV2)")
async def get_pos_charge(
    session_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    verifier: Annotated[VerifyPayL1Settlement, Depends(get_l1_verifier)],
    routers: Annotated[tuple[PayoutRouter, ...], Depends(get_payout_routers)],
    engine: Annotated[Any, Depends(get_pay_engine)],
    payer_lookup: Annotated[PayerLookup | None, Depends(get_payer_lookup)],
) -> JSONResponse:
    try:
        _require_pay_network(network)
        pos = await _require_pos_session(request, redis, maker)
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _not_found()
        session = await _overlay_stablecoin(maker, await _load_session(redis, session_id))
        if session.merchant_id != str(pos.merchant.id):
            raise _not_found()
    except PayApiError as exc:
        return exc.response()
    session = await _maybe_auto_confirm_kas_session(
        redis,
        session,
        network=network,
        verifier=verifier,
        routers=routers,
        engine=engine,
        maker=maker,
        payer_lookup=payer_lookup,
    )
    await _maybe_emit_expired(maker, session)
    return _session_response(session)


def _extract_item_label(order: PayOrder) -> str | None:
    items = order.line_items
    if isinstance(items, list) and items:
        first = items[0]
        if isinstance(first, dict) and isinstance(first.get("name"), str):
            return str(first["name"])
    return None


def _order_display_state(order: PayOrder, now: datetime) -> str:
    if order.reconciliation_status == "refunded":
        return "refunded"
    if order.status == "settled":
        return "confirmed"
    if now >= order.rate_expires_at:
        return "quote_expired"
    return "ready_to_pay"


def _order_settled_amount(order: PayOrder) -> str | None:
    if order.status != "settled":
        return None
    if order.settlement_asset == "KAS":
        return kas_str(order.net_settlement_sompi)
    return usd_str(order.net_settlement_usd)


@router.get("/receipts/today", summary="Read-only list of today's (UTC) receipts for this POS merchant")
async def get_pos_receipts_today(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        pos = await _require_pos_session(request, redis, maker)
        now = _now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        async with maker() as db:
            orders = (
                (
                    await db.execute(
                        select(PayOrder)
                        .where(
                            PayOrder.merchant_id == pos.merchant.id,
                            PayOrder.created_at >= day_start,
                        )
                        .order_by(PayOrder.created_at.desc())
                        .limit(POS_RECEIPTS_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
        receipts: list[dict[str, Any]] = []
        for order in orders:
            state = _order_display_state(order, now)
            if order.status != "settled":
                try:
                    live = await _load_session(redis, order.session_id)
                    state, _ = display_state(live, now)
                except PayApiError:
                    pass
            receipts.append(
                {
                    "session_id": order.session_id,
                    "order_id": order.order_id,
                    "created_at": _iso(order.created_at),
                    "confirmed_at": _iso(order.settled_at),
                    "amount_usd": usd_str(order.amount_usd),
                    "fiat_currency": "USD",
                    "settlement_asset": order.settlement_asset,
                    "settled_amount": _order_settled_amount(order),
                    "display_state": state,
                    "item_label": _extract_item_label(order),
                    "kaspa_tx_hash": order.kas_tx_id,
                }
            )
        return _json({"receipts": receipts})
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "POS receipts unavailable; retry").response()
