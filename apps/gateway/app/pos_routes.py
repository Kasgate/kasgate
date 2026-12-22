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
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp, Receive, Scope, Send

from app.deps import get_redis, get_sessionmaker
from app.models import Merchant, PayOrder, PosStaffPin
from app.pay_checkout import (
    _SESSION_ID_RE,
    LINK_SESSION_CONTEXT,
    CreateSessionRequest,
    LinkSessionContext,
    PayApiError,
    _load_session,
    _maybe_emit_expired,
    _not_found,
    _overlay_stablecoin,
    _parse_body,
    _require_pay_network,
    _session_response,
    create_session,
    display_state,
    get_pay_network,
    get_settlement_validator,
)
from app.pay_links import _stablecoin_payout
from app.pay_orders import LineItem, kas_str, usd_str
from app.security import client_ip, get_current_merchant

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
    if n < 1024 or r < 1 or p < 1 or not expected:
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
        async with maker() as db:
            active_pins = (
                (
                    await db.execute(
                        select(PosStaffPin).where(
                            PosStaffPin.merchant_id == merchant.id,
                            PosStaffPin.is_active.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if len(active_pins) >= POS_PIN_MAX_ACTIVE:
                raise PayApiError(
                    409,
                    "pos_pin_limit_reached",
                    f"merchant has reached the maximum of {POS_PIN_MAX_ACTIVE} active POS staff PINs",
                )
            for existing in active_pins:
                if verify_pos_pin(pin, existing.pin_hash):
                    raise PayApiError(
                        409,
                        "pos_pin_already_exists",
                        "an active staff PIN with those digits already exists for this merchant",
                    )
            row = PosStaffPin(
                merchant_id=merchant.id,
                label=label,
                pin_hash=hash_pos_pin(pin),
                is_active=True,
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return _json(_pin_payload(row), status_code=201)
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
        try:
            current_fails = await redis.get(fail_key)
            if current_fails is not None and int(_text(current_fails)) >= POS_UNLOCK_MAX_FAILS:
                ttl = await redis.ttl(fail_key)
                retry_after = str(max(1, int(ttl) if ttl and ttl > 0 else POS_UNLOCK_WINDOW_SECONDS))
                return _json(
                    {
                        "error": "rate_limited",
                        "message": "too many failed POS unlock attempts; try again later",
                    },
                    status_code=429,
                    headers={"Retry-After": retry_after},
                )
        except RedisError:
            return PayApiError(503, "service_unavailable", "POS unlock unavailable; retry").response()

        merchant_uuid = _parse_uuid(body.merchant_id.strip())
        matched_pin: PosStaffPin | None = None
        merchant: Merchant | None = None
        supported_assets: list[str] = ["KAS"]

        async with maker() as db:
            if merchant_uuid is not None:
                merchant = await db.get(Merchant, merchant_uuid)
            if merchant is not None and merchant.is_active:
                active_pins = (
                    (
                        await db.execute(
                            select(PosStaffPin).where(
                                PosStaffPin.merchant_id == merchant.id,
                                PosStaffPin.is_active.is_(True),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if not active_pins:
                    verify_pos_pin(body.pin, _DUMMY_PIN_HASH)
                else:
                    # Check every active PIN without early break to keep verification timing uniform.
                    for candidate in active_pins:
                        if verify_pos_pin(body.pin, candidate.pin_hash):
                            matched_pin = candidate
            else:
                verify_pos_pin(body.pin, _DUMMY_PIN_HASH)

            if merchant is None or not merchant.is_active or matched_pin is None:
                try:
                    fails = await redis.incr(fail_key)
                    if fails == 1 or (await redis.ttl(fail_key)) < 0:
                        await redis.expire(fail_key, POS_UNLOCK_WINDOW_SECONDS)
                except RedisError:
                    logger.warning("could not update POS unlock failure counter")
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
        currency = body.fiat_currency.strip().upper()
        if currency != "USD":
            raise PayApiError(422, "unsupported_currency", "only USD is supported for fiat_currency")
        asset = body.settlement_asset.strip().upper()
        if asset not in _SUPPORTED_SETTLEMENT_ASSETS:
            raise PayApiError(422, "unsupported_asset", "settlement_asset must be KAS, USDC, or USDT")
        item_label = _parse_item_label(body.item_label)

        if asset == "KAS":
            chain, address = "kaspa", pos.merchant.kaspa_address
        else:
            async with maker() as db:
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
            "amount_usd": amount_str,
            "settlement_asset": asset,
            "settlement_chain": chain,
            "settlement_address": address,
            "order_id": f"pos-{secrets.token_hex(6)}",
        }
        if item_label is not None:
            session_body["line_items"] = [LineItem(name=item_label, unit_usd=amount_str, quantity=1).model_dump()]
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
