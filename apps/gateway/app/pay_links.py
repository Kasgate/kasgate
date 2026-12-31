"""Shareable no-code KasGate Pay payment links (Pay v2 "Invisible Crypto", Phase A).

Merchant routes (Authorization: Bearer kg_<api key>, strictly scoped to the authenticated merchant):

* POST   /v1/pay/links            create a reusable or single-use link (fixed price or customer-entered amount)
* GET    /v1/pay/links            list this merchant's links
* GET    /v1/pay/links/{link_id}  one link (404 for another merchant's link)
* PATCH  /v1/pay/links/{link_id}  update title, description, amounts, asset, reusability, active flag, expiry
* DELETE /v1/pay/links/{link_id}  deactivate the link (soft delete: past orders keep their pay_link_id)

Public routes (IP rate limited, no merchant secrets):

* GET  /v1/pay/links/public/{slug}           the buyer-facing link: amounts, asset, merchant display name, status
* POST /v1/pay/links/public/{slug}/sessions  open an ordinary Pay checkout session bound to the link

Every session opened from a link pays exactly like POST /v1/pay/sessions: direct KAS goes straight to the merchant's
own Kaspa address; stablecoin links settle through the non-custodial 2-output swap checkout. KasGate never holds funds.
"""

import json
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.deps import get_redis, get_sessionmaker
from app.models import Merchant, MerchantPayoutProfile, PayLink, PayOrder, StablecoinSettlement
from app.pay_checkout import (
    EXPIRED_RETENTION_SECONDS,
    LINK_SESSION_CONTEXT,
    SESSION_TTL_SECONDS,
    SWAP_CHECKOUT_RAILS,
    CreateSessionRequest,
    LinkSessionContext,
    PayApiError,
    _parse_body,
    create_session,
    get_pay_network,
    session_key,
)
from app.pay_orders import usd_str
from app.security import RateLimit, get_current_merchant, limit_by_ip
from app.walletless_auth import merchant_has_payout_configured

logger = logging.getLogger("kasgate.pay.links")

NO_STORE: Final = {"Cache-Control": "no-store"}
RATE_LIMIT_PAY_LINKS: Final = RateLimit("pay_links", "rl_unpaid_proxy_per_minute", 60)
SLUG_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
SLUG_ALPHABET: Final = "abcdefghijklmnopqrstuvwxyz0123456789"
AUTO_SLUG_LENGTH: Final = 10
AUTO_SLUG_ATTEMPTS: Final = 8
RESERVED_SLUGS: Final = frozenset(
    {
        "v1",
        "api",
        "docs",
        "new",
        "pos",
        "admin",
        "public",
        "links",
        "sessions",
        "checkout",
        "pay",
        "health",
        "webhooks",
        "export",
        "status",
        "settings",
        "login",
        "signup",
        "static",
        "assets",
    }
)
MAX_LINKS_PER_MERCHANT: Final = 1000
LIST_LIMIT_MAX: Final = 200
_AMOUNT_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,2})?$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UUID_RE: Final = re.compile(r"^[0-9a-fA-F-]{36}$")

router = APIRouter(prefix="/v1/pay/links", tags=["pay"])


def _json(content: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content, headers=NO_STORE)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else usd_str(Decimal(value))


def _now() -> datetime:
    return datetime.now(UTC)


def link_status(link: PayLink, now: datetime | None = None) -> Literal["active", "completed", "expired", "inactive"]:
    moment = now or _now()
    if not link.reusable and link.completed_at is not None:
        return "completed"
    if not link.is_active:
        return "inactive"
    if link.expires_at is not None and moment >= link.expires_at:
        return "expired"
    return "active"


# ---------------------------------------------------------------- schemas


def _parse_fiat(value: object) -> object:
    if value is None or isinstance(value, str):
        return value
    raise ValueError("must be a decimal string with at most 2 decimal places")


class _LinkFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    amount_mode: Literal["fixed", "custom"] | None = None
    fiat_amount: str | None = Field(default=None, max_length=20)
    min_fiat_amount: str | None = Field(default=None, max_length=20)
    max_fiat_amount: str | None = Field(default=None, max_length=20)
    fiat_currency: str | None = Field(default=None, max_length=8)
    settlement_asset: str | None = Field(default=None, max_length=8)
    reusable: bool | None = None
    expires_at: str | None = Field(default=None, max_length=40)

    @field_validator("title", "description")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _CONTROL_RE.search(value):
            raise ValueError("must not contain control characters")
        stripped = value.strip()
        return stripped or None

    @field_validator("fiat_amount", "min_fiat_amount", "max_fiat_amount", mode="before")
    @classmethod
    def _fiat(cls, value: object) -> object:
        return _parse_fiat(value)


class PayLinkCreate(_LinkFields):
    slug: str | None = Field(default=None, min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    amount_mode: Literal["fixed", "custom"] = "fixed"
    is_active: bool | None = None


class PayLinkUpdate(_LinkFields):
    is_active: bool | None = None


class PublicLinkSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    fiat_amount: str | None = Field(default=None, min_length=1, max_length=20)
    settlement_asset: str | None = Field(default=None, min_length=2, max_length=8)
    # Only for stablecoin links: the buyer's own Kaspa refund address required by the non-custodial swap checkout.
    buyer_refund_address: str | None = Field(default=None, min_length=1, max_length=128)


def _fiat(raw: str | None, name: str) -> Decimal | None:
    if raw is None:
        return None
    if not _AMOUNT_RE.fullmatch(raw):
        raise PayApiError(422, "invalid_amount", f"{name} must be a decimal string with at most 2 decimal places")
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise PayApiError(422, "invalid_amount", f"{name} is not a valid amount") from None


def _expiry(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    try:
        value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        # OverflowError: an extreme timezone offset can push the UTC value outside the representable date range.
        raise PayApiError(422, "invalid_expires_at", "expires_at must be an ISO-8601 timestamp") from None


def _check_slug(slug: str) -> str:
    value = slug.strip().lower()
    if not SLUG_RE.fullmatch(value):
        raise PayApiError(422, "invalid_slug", "slug must be 1-64 lowercase letters, digits or hyphens")
    if value in RESERVED_SLUGS:
        raise PayApiError(422, "reserved_slug", f"slug '{value}' is reserved")
    return value


def _check_amounts(
    amount_mode: str, fiat_amount: Decimal | None, minimum: Decimal | None, maximum: Decimal | None
) -> None:
    if amount_mode == "fixed":
        if fiat_amount is None or fiat_amount <= 0:
            raise PayApiError(422, "invalid_amount", "a fixed payment link needs fiat_amount greater than 0")
        if minimum is not None or maximum is not None:
            raise PayApiError(422, "invalid_amount", "min_fiat_amount / max_fiat_amount apply to custom links only")
        return
    if fiat_amount is not None:
        raise PayApiError(422, "invalid_amount", "a custom payment link has no fixed fiat_amount")
    for name, value in (("min_fiat_amount", minimum), ("max_fiat_amount", maximum)):
        if value is not None and value <= 0:
            raise PayApiError(422, "invalid_amount", f"{name} must be greater than 0")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise PayApiError(422, "invalid_amount", "min_fiat_amount must not exceed max_fiat_amount")


def _currency(raw: str | None) -> str:
    from app.fiat_fx import FILING_CURRENCIES

    value = (raw or "USD").strip().upper()
    if value not in FILING_CURRENCIES:
        raise PayApiError(
            422,
            "unsupported_currency",
            "fiat_currency must be one of " + ", ".join(FILING_CURRENCIES),
        )
    return value


def _check_currency_decimals(currency: str, *amounts: Decimal | None) -> None:
    if currency != "JPY":
        return
    for amount in amounts:
        if amount is not None and Decimal(amount) != Decimal(amount).to_integral_value():
            raise PayApiError(422, "invalid_amount", "JPY amounts must be whole numbers")


def _asset(raw: str | None) -> str:
    value = (raw or "KAS").strip().upper()
    if value not in ("KAS", "USDC", "USDT"):
        raise PayApiError(422, "unsupported_asset", "settlement_asset must be KAS, USDC or USDT")
    return value


def link_payload(link: PayLink) -> dict[str, Any]:
    origin = (get_settings().kasgate_public_origin or "").strip().rstrip("/")
    if not origin.lower().startswith(("https://", "http://")):
        origin = "https://kasgate.app"
    return {
        "id": str(link.id),
        "slug": link.slug,
        "url": f"{origin}/pay/{link.slug}",
        "title": link.title,
        "description": link.description,
        "amount_mode": link.amount_mode,
        "fiat_amount": _amount(link.fiat_amount),
        "min_fiat_amount": _amount(link.min_fiat_amount),
        "max_fiat_amount": _amount(link.max_fiat_amount),
        "fiat_currency": link.fiat_currency,
        "settlement_asset": link.settlement_asset,
        "reusable": link.reusable,
        "is_active": link.is_active,
        "status": link_status(link),
        "completed_at": _iso(link.completed_at),
        "expires_at": _iso(link.expires_at),
        "created_at": _iso(link.created_at),
        "updated_at": _iso(link.updated_at),
    }


def public_payload(link: PayLink, merchant_display_name: str) -> dict[str, Any]:
    return {
        "id": str(link.id),
        "slug": link.slug,
        "merchant_display_name": merchant_display_name,
        "title": link.title,
        "description": link.description,
        "amount_mode": link.amount_mode,
        "fiat_amount": _amount(link.fiat_amount),
        "min_fiat_amount": _amount(link.min_fiat_amount),
        "max_fiat_amount": _amount(link.max_fiat_amount),
        "fiat_currency": link.fiat_currency,
        "settlement_asset": link.settlement_asset,
        "reusable": link.reusable,
        "status": link_status(link),
        "expires_at": _iso(link.expires_at),
    }


# ---------------------------------------------------------------- merchant CRUD


def _not_found() -> PayApiError:
    return PayApiError(404, "pay_link_not_found", "no such payment link for this merchant")


def _link_uuid(link_id: str) -> uuid.UUID:
    if not _UUID_RE.fullmatch(link_id):
        raise _not_found()
    try:
        return uuid.UUID(link_id)
    except ValueError:
        raise _not_found() from None


async def _owned_link(db: AsyncSession, merchant: Merchant, link_id: str, *, lock: bool = False) -> PayLink:
    statement = select(PayLink).where(PayLink.id == _link_uuid(link_id), PayLink.merchant_id == merchant.id)
    if lock:
        statement = statement.with_for_update()
    link = (await db.execute(statement)).scalar_one_or_none()
    if link is None:
        raise _not_found()
    return link


@router.post("", status_code=201, summary="Create a shareable no-code payment link")
async def create_link(
    request: Request,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        body = await _parse_body(request, PayLinkCreate)
        if body.title is None:
            raise PayApiError(422, "invalid_request", "title must not be blank")
        slug = _check_slug(body.slug) if body.slug is not None else None
        fiat_amount = _fiat(body.fiat_amount, "fiat_amount")
        minimum = _fiat(body.min_fiat_amount, "min_fiat_amount")
        maximum = _fiat(body.max_fiat_amount, "max_fiat_amount")
        _check_amounts(body.amount_mode, fiat_amount, minimum, maximum)
        currency = _currency(body.fiat_currency)
        _check_currency_decimals(currency, fiat_amount, minimum, maximum)
        asset = _asset(body.settlement_asset)
        expires_at = _expiry(body.expires_at)
        if expires_at is not None and expires_at <= _now():
            raise PayApiError(422, "invalid_expires_at", "expires_at must be in the future")
    except PayApiError as exc:
        return exc.response()
    try:
        desired_active = True if body.is_active is None else body.is_active
        async with maker() as db:
            if desired_active:
                has_payout = await merchant_has_payout_configured(db, merchant)
                if not has_payout:
                    return PayApiError(
                        409,
                        "payout_not_configured",
                        "configure a Kaspa or stablecoin payout address before activating a payment link",
                    ).response()
                if asset == "KAS" and merchant.kaspa_address is None:
                    return PayApiError(
                        409,
                        "kaspa_payout_required",
                        "a Kaspa payout address is required for Direct KAS payment links",
                    ).response()
            count = (
                await db.execute(select(func.count(PayLink.id)).where(PayLink.merchant_id == merchant.id))
            ).scalar_one()
            if int(count) >= MAX_LINKS_PER_MERCHANT:
                return PayApiError(409, "pay_link_limit_reached", "this merchant has too many payment links").response()
        for attempt in range(AUTO_SLUG_ATTEMPTS):
            candidate = slug or "".join(secrets.choice(SLUG_ALPHABET) for _ in range(AUTO_SLUG_LENGTH))
            if slug is None and candidate in RESERVED_SLUGS:
                continue
            link = PayLink(
                id=uuid.uuid4(),
                merchant_id=merchant.id,
                slug=candidate,
                title=body.title,
                description=body.description,
                amount_mode=body.amount_mode,
                fiat_amount=fiat_amount,
                min_fiat_amount=minimum,
                max_fiat_amount=maximum,
                fiat_currency=currency,
                settlement_asset=asset,
                reusable=True if body.reusable is None else body.reusable,
                is_active=desired_active,
                expires_at=expires_at,
            )
            try:
                async with maker.begin() as db:
                    db.add(link)
                    await db.flush()
                    await db.refresh(link)
                    payload = link_payload(link)
                return _json(payload, 201)
            except IntegrityError:
                if slug is not None:
                    return PayApiError(409, "slug_taken", "this slug is already used by a payment link").response()
                if attempt + 1 == AUTO_SLUG_ATTEMPTS:
                    break
    except (SQLAlchemyError, OSError):
        logger.exception("could not create a payment link")
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    return PayApiError(503, "service_unavailable", "could not allocate a slug; retry").response()


@router.get("", summary="List this merchant's payment links")
async def list_links(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    limit: Annotated[int, Query(ge=1, le=LIST_LIMIT_MAX)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> JSONResponse:
    try:
        async with maker() as db:
            total = (
                await db.execute(select(func.count(PayLink.id)).where(PayLink.merchant_id == merchant.id))
            ).scalar_one()
            links = (
                (
                    await db.execute(
                        select(PayLink)
                        .where(PayLink.merchant_id == merchant.id)
                        .order_by(PayLink.created_at.desc(), PayLink.id)
                        .limit(limit)
                        .offset(offset)
                    )
                )
                .scalars()
                .all()
            )
            payload = [link_payload(link) for link in links]
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    return _json({"links": payload, "total": int(total), "limit": limit, "offset": offset})


# Public routes are declared before /{link_id} so "public" is never read as a link id.


async def _public_link(db: AsyncSession, slug: str) -> tuple[PayLink, Merchant]:
    value = slug.strip().lower()
    if not SLUG_RE.fullmatch(value):
        raise PayApiError(404, "pay_link_not_found", "no such payment link")
    row = (
        await db.execute(
            select(PayLink, Merchant).join(Merchant, Merchant.id == PayLink.merchant_id).where(PayLink.slug == value)
        )
    ).one_or_none()
    if row is None:
        raise PayApiError(404, "pay_link_not_found", "no such payment link")
    return row[0], row[1]


@router.get(
    "/public/{slug}",
    summary="Buyer-facing payment link (no merchant secrets)",
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY_LINKS))],
)
async def public_link(
    slug: str,
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    network: Annotated[str, Depends(get_pay_network)],
) -> JSONResponse:
    try:
        async with maker() as db:
            link, merchant = await _public_link(db, slug)
            payload = public_payload(link, merchant.display_name)
            if not merchant.is_active and payload["status"] == "active":
                payload["status"] = "inactive"
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    return _json(payload)


def _link_amount(link: PayLink, requested: str | None) -> Decimal:
    if link.amount_mode == "fixed":
        fixed = Decimal(link.fiat_amount or 0).quantize(Decimal("0.01"))
        if requested is not None:
            given = _fiat(requested, "fiat_amount")
            if given != fixed:
                raise PayApiError(409, "amount_mismatch", f"this payment link has a fixed amount of {usd_str(fixed)}")
        return fixed
    if requested is None:
        raise PayApiError(422, "amount_required", "this payment link asks the customer to enter fiat_amount")
    amount = _fiat(requested, "fiat_amount")
    if amount is None:
        raise PayApiError(422, "amount_required", "this payment link asks the customer to enter fiat_amount")
    if amount <= 0:
        raise PayApiError(422, "invalid_amount", "fiat_amount must be greater than 0")
    if link.min_fiat_amount is not None and amount < link.min_fiat_amount:
        raise PayApiError(422, "amount_out_of_range", f"fiat_amount must be at least {usd_str(link.min_fiat_amount)}")
    if link.max_fiat_amount is not None and amount > link.max_fiat_amount:
        raise PayApiError(422, "amount_out_of_range", f"fiat_amount must be at most {usd_str(link.max_fiat_amount)}")
    return amount


RAIL_CHAINS: Final[dict[str, str]] = {
    "base:usdc": "base",
    "base:usdt": "base",
    "bnb:usdt": "bnb",
    "solana:usdt": "solana",
}


async def _stablecoin_payout(db: AsyncSession, merchant_id: uuid.UUID, asset: str) -> tuple[str, str] | None:
    """(checkout chain, merchant payout address) from merchant_payout_profiles FIRST, falling back to the merchant's
    latest settlement on a live rail of that asset. None when there is none."""
    profile = (
        await db.execute(
            select(MerchantPayoutProfile.settlement_asset, MerchantPayoutProfile.settlement_address).where(
                MerchantPayoutProfile.merchant_id == merchant_id,
                MerchantPayoutProfile.settlement_asset.is_not(None),
                MerchantPayoutProfile.settlement_address.is_not(None),
            )
        )
    ).one_or_none()
    if profile is not None and profile[0] is not None and profile[1] is not None:
        slug_asset, _, slug_chain = str(profile[0]).partition(":")
        if slug_asset.upper() == asset.upper() and (asset.upper(), slug_chain) in SWAP_CHECKOUT_RAILS:
            return slug_chain, str(profile[1])
    rails = tuple(rail.value for (rail_asset, _chain), rail in SWAP_CHECKOUT_RAILS.items() if rail_asset == asset)
    row = (
        await db.execute(
            select(StablecoinSettlement.rail, StablecoinSettlement.merchant_payout_address)
            .where(StablecoinSettlement.merchant_id == merchant_id, StablecoinSettlement.rail.in_(rails))
            .order_by(StablecoinSettlement.created_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None or row[0] not in RAIL_CHAINS:
        return None
    return RAIL_CHAINS[row[0]], str(row[1])


@router.post(
    "/public/{slug}/sessions",
    status_code=201,
    summary="Open a Pay checkout session from a payment link",
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY_LINKS))],
)
async def public_link_session(
    slug: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        body = await _parse_body(request, PublicLinkSessionRequest)
        async with maker() as db:
            link, merchant = await _public_link(db, slug)
            status = link_status(link)
            if status == "completed":
                raise PayApiError(409, "pay_link_completed", "this single-use payment link has already been paid")
            if status in ("inactive", "expired"):
                raise PayApiError(410, "pay_link_" + status, f"this payment link is {status}")
            if not merchant.is_active:
                raise PayApiError(410, "pay_link_inactive", "this payment link is inactive")
            amount = _link_amount(link, body.fiat_amount)
            link_currency = link.fiat_currency
            _check_currency_decimals(link_currency, amount)
            if body.settlement_asset is not None and _asset(body.settlement_asset) != link.settlement_asset:
                raise PayApiError(
                    422,
                    "settlement_asset_mismatch",
                    f"this payment link settles in {link.settlement_asset}; settlement_asset cannot be changed",
                )
            asset = link.settlement_asset
            if not await merchant_has_payout_configured(db, merchant):
                raise PayApiError(
                    409,
                    "payout_not_configured",
                    "this merchant has not configured a payout address yet",
                )
            if asset == "KAS":
                if merchant.kaspa_address is None:
                    raise PayApiError(
                        409,
                        "kaspa_payout_required",
                        "this merchant does not have a Kaspa payout address configured for Direct KAS checkout",
                    )
                chain, address = "kaspa", merchant.kaspa_address
            else:
                payout = await _stablecoin_payout(db, merchant.id, asset)
                if payout is None:
                    raise PayApiError(
                        409,
                        "stablecoin_payout_address_unavailable",
                        "this merchant has no stablecoin payout address on record for this asset yet",
                    )
                chain, address = payout
            link_id = str(link.id)
            single_use = not link.reusable
            merchant_id = str(merchant.id)
            title = link.title
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    session_body: dict[str, Any] = {
        "merchant_id": merchant_id,
        "item_name": title,
        "settlement_asset": asset,
        "settlement_chain": chain,
        "settlement_address": address,
        "order_id": f"link-{slug.strip().lower()}"[:128],
    }
    if link_currency == "USD":
        session_body["amount_usd"] = usd_str(amount)
    else:
        from app.fiat_fx import fiat_str

        session_body["fiat_amount"] = fiat_str(amount, link_currency)
        session_body["fiat_currency"] = link_currency
    if asset != "KAS" and body.buyer_refund_address is not None:
        session_body["buyer_refund_address"] = body.buyer_refund_address
    try:
        session_request = CreateSessionRequest.model_validate(session_body)
    except ValidationError:
        return PayApiError(422, "invalid_request", "the payment link could not open a checkout session").response()
    link_is_stablecoin = asset != "KAS"
    claim_key = single_use_claim_key(link_id)
    claim_token = secrets.token_hex(16)
    if single_use:
        # At most one live open checkout per single-use link: atomic claim held for the session lifetime +
        # retention (an expired quote can still be refreshed within retention). Released if creation fails.
        try:
            claimed = await redis.set(claim_key, claim_token, nx=True, ex=SINGLE_USE_CLAIM_TTL_SECONDS)
        except RedisError:
            return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
        if not claimed:
            try:
                holder = _text(await redis.get(claim_key))
            except RedisError:
                return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
            if holder is None or not holder.startswith("pay_"):
                return PayApiError(
                    409, "pay_link_session_open", "a checkout for this single-use payment link is already open"
                ).response()
            # Held by an earlier session: free the claim only if that session can no longer be paid or refreshed.
            try:
                holder_gone = await _claim_holder_gone(redis, maker, holder)
            except (RedisError, SQLAlchemyError, OSError):
                return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
            if not holder_gone:
                return PayApiError(
                    409, "pay_link_session_open", "a checkout for this single-use payment link is already open"
                ).response()
            await _release_claim(redis, claim_key, holder)
            if not await redis.set(claim_key, claim_token, nx=True, ex=SINGLE_USE_CLAIM_TTL_SECONDS):
                return PayApiError(
                    409, "pay_link_session_open", "a checkout for this single-use payment link is already open"
                ).response()
    token = LINK_SESSION_CONTEXT.set(
        LinkSessionContext(body=session_request, pay_link_id=link_id, trusted_merchant=link_is_stablecoin)
    )
    try:
        response = await create_session(
            request,
            redis,
            get_pay_network(),
            _oracle(request),
            _validator(),
            maker,
            getattr(request.app.state, "engine", None),
        )
    except BaseException:
        if single_use:
            await _release_claim(redis, claim_key, claim_token)
        raise
    finally:
        LINK_SESSION_CONTEXT.reset(token)
    if response.status_code != 201 and single_use:
        await _release_claim(redis, claim_key, claim_token)
    if response.status_code == 201:
        # Re-check after opening: a concurrent confirmation may have completed a single-use link meanwhile.
        # Fail closed: if the link cannot be re-read, the new session is discarded rather than left payable.
        try:
            async with maker() as db:
                fresh = await db.get(PayLink, uuid.UUID(link_id))
            closed = "inactive" if fresh is None else link_status(fresh)
        except (SQLAlchemyError, OSError):
            await _discard_session(redis, response)
            if single_use:
                await _release_claim(redis, claim_key, claim_token)
            return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
        if closed != "active":
            await _discard_session(redis, response)
            if single_use:
                await _release_claim(redis, claim_key, claim_token)
            code = 409 if closed == "completed" else 410
            return PayApiError(code, "pay_link_" + closed, f"this payment link is {closed}").response()
        if single_use:
            session_id = _response_session_id(response)
            if session_id is None or not await _replace_claim(redis, claim_key, claim_token, session_id):
                await _discard_session(redis, response)
                return PayApiError(503, "service_unavailable", "could not reserve this payment link; retry").response()
    return response


SINGLE_USE_CLAIM_TTL_SECONDS: Final = SESSION_TTL_SECONDS + EXPIRED_RETENTION_SECONDS


def single_use_claim_key(link_id: str) -> str:
    return f"kasgate:pay:link:single_use:{link_id}"


def _text(value: object) -> str | None:
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


async def _release_claim(redis: Redis, key: str, value: str) -> None:
    try:
        if _text(await redis.get(key)) == value:
            await redis.delete(key)
    except RedisError:
        logger.warning("could not release payment link claim %s", key)


async def _replace_claim(redis: Redis, key: str, old: str, new: str) -> bool:
    try:
        if _text(await redis.get(key)) != old:
            return False
        await redis.set(key, new, ex=SINGLE_USE_CLAIM_TTL_SECONDS)
        return True
    except RedisError:
        return False


async def _claim_holder_gone(redis: Redis, maker: async_sessionmaker[AsyncSession], session_id: str) -> bool:
    """True when the session holding a single-use link claim no longer exists in Redis and its order (if any) is not
    settled. Redis errors propagate (fail closed: the caller answers 503)."""
    if await redis.exists(session_key(session_id)):
        return False
    async with maker() as db:
        status = (
            await db.execute(select(PayOrder.status).where(PayOrder.session_id == session_id))
        ).scalar_one_or_none()
    return status != "settled"


def _response_session_id(response: JSONResponse) -> str | None:
    try:
        data = json.loads(bytes(response.body))
    except ValueError:
        return None
    value = data.get("session_id") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


async def _discard_session(redis: Redis, response: JSONResponse) -> None:
    """Drop a just-created session that must not stay payable (its id was never returned to the buyer)."""
    session_id = _response_session_id(response)
    if session_id is None:
        return
    try:
        await redis.delete(session_key(session_id))
    except RedisError:
        logger.warning("could not discard the refused payment link session %s", session_id)


def _oracle(request: Request) -> Any:
    from app.deps import get_oracle

    override = request.app.dependency_overrides.get(get_oracle)
    return override() if override is not None else get_oracle(request)


def _validator() -> Any:
    from app.pay_checkout import get_settlement_validator

    return get_settlement_validator()


@router.get("/{link_id}", summary="One payment link of this merchant")
async def get_link(
    link_id: str,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        async with maker() as db:
            link = await _owned_link(db, merchant, link_id)
            payload = link_payload(link)
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    return _json(payload)


@router.patch("/{link_id}", summary="Update a payment link of this merchant")
async def update_link(
    link_id: str,
    request: Request,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        body = await _parse_body(request, PayLinkUpdate)
        changes = body.model_fields_set
        async with maker.begin() as db:
            link = await _owned_link(db, merchant, link_id, lock=True)
            mode = body.amount_mode or link.amount_mode
            fiat_amount = _fiat(body.fiat_amount, "fiat_amount") if "fiat_amount" in changes else link.fiat_amount
            minimum = (
                _fiat(body.min_fiat_amount, "min_fiat_amount") if "min_fiat_amount" in changes else link.min_fiat_amount
            )
            maximum = (
                _fiat(body.max_fiat_amount, "max_fiat_amount") if "max_fiat_amount" in changes else link.max_fiat_amount
            )
            if mode == "custom" and "fiat_amount" not in changes:
                fiat_amount = None
            if mode == "fixed":
                if "min_fiat_amount" not in changes:
                    minimum = None
                if "max_fiat_amount" not in changes:
                    maximum = None
            _check_amounts(mode, None if fiat_amount is None else Decimal(fiat_amount), minimum, maximum)
            if "title" in changes:
                if body.title is None:
                    raise PayApiError(422, "invalid_request", "title must not be blank")
                link.title = body.title
            if "description" in changes:
                link.description = body.description
            link.amount_mode = mode
            link.fiat_amount = fiat_amount
            link.min_fiat_amount = minimum
            link.max_fiat_amount = maximum
            if "fiat_currency" in changes:
                link.fiat_currency = _currency(body.fiat_currency)
            _check_currency_decimals(link.fiat_currency, link.fiat_amount, link.min_fiat_amount, link.max_fiat_amount)
            if "settlement_asset" in changes:
                link.settlement_asset = _asset(body.settlement_asset)
            if body.reusable is not None:
                link.reusable = body.reusable
            if body.is_active is not None:
                link.is_active = body.is_active
            if link.is_active:
                if not await merchant_has_payout_configured(db, merchant):
                    raise PayApiError(
                        409,
                        "payout_not_configured",
                        "configure a Kaspa or stablecoin payout address before activating a payment link",
                    )
                if link.settlement_asset == "KAS" and merchant.kaspa_address is None:
                    raise PayApiError(
                        409,
                        "kaspa_payout_required",
                        "a Kaspa payout address is required for Direct KAS payment links",
                    )
            if "expires_at" in changes:
                new_expiry = _expiry(body.expires_at)
                if new_expiry is not None and new_expiry <= _now():
                    raise PayApiError(422, "invalid_expires_at", "expires_at must be in the future")
                link.expires_at = new_expiry
            link.updated_at = _now()
            await db.flush()
            await db.refresh(link)
            payload = link_payload(link)
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    return _json(payload)


@router.delete("/{link_id}", summary="Deactivate a payment link of this merchant")
async def delete_link(
    link_id: str,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> JSONResponse:
    try:
        async with maker.begin() as db:
            link = await _owned_link(db, merchant, link_id, lock=True)
            link.is_active = False
            link.updated_at = _now()
            await db.flush()
            await db.refresh(link)
            payload = link_payload(link)
    except PayApiError as exc:
        return exc.response()
    except (SQLAlchemyError, OSError):
        return PayApiError(503, "service_unavailable", "payment links are unavailable; retry").response()
    return _json(payload)
