"""Opt-in "Merchants Accepting KasGate" showcase: public listing, merchant self service, and admin moderation.

* `GET /v1/merchants` is public and returns only profiles that are opted in, approved, and owned by a merchant
  whose email is verified and whose account is active.
* `GET|PUT /api/merchant/showcase` lets an authenticated merchant read and maintain its own profile.
* `GET /api/admin/merchants/showcase` and `POST /api/admin/merchants/showcase/{profile_id}/review` are limited to
  platform admin merchants (`UPSTREAM_ADMIN_MERCHANT_IDS`).

Anti bait and switch: a submission (opted_in true on a profile that is not already pending or approved) goes to
`pending`; editing any public field of an approved profile, or opting an approved profile back in after opting out,
returns it to `pending`, which hides it from the public listing until an admin approves it again.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, field_validator
from redis.asyncio import Redis
from sqlalchemy import Select, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.deps import get_db_session, get_redis
from app.merchant_stats import public_merchants
from app.models import (
    SHOWCASE_CATEGORIES,
    SHOWCASE_CHANNEL_TYPES,
    Channel,
    ChannelStatus,
    Merchant,
    MerchantShowcaseProfile,
    PayLink,
)
from app.pay_links import link_status
from app.schemas import _LOCAL_HOST_SUFFIXES, is_forbidden_ip
from app.security import RateLimit, enforce_rate_limit, get_current_merchant, is_upstream_admin

router = APIRouter(tags=["merchant-showcase"])

CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
RedisDep = Annotated[Redis, Depends(get_redis)]

# Per merchant: profile writes.
RATE_LIMIT_SHOWCASE_UPDATE = RateLimit(
    "merchant_showcase_update", "rl_merchant_showcase_update_per_merchant_per_hour", 3600
)

SLUG_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]{1,78}[a-z0-9]$")
SLUG_MAX: Final = 80
URL_MAX: Final = 500
PUBLIC_FIELDS: Final[tuple[str, ...]] = (
    "business_name",
    "slug",
    "website_url",
    "logo_url",
    "short_description",
    "channel_type",
    "category",
    "city",
    "country",
    "pay_link_slug",
)
CATEGORY_LABELS: Final[dict[str, str]] = {
    "retail": "Retail",
    "food-and-drink": "Food and Drink",
    "digital-goods": "Digital Goods",
    "services": "Services",
    "hospitality": "Hospitality",
    "gaming": "Gaming",
    "other": "Other",
}
CHANNEL_TYPE_LABELS: Final[dict[str, str]] = {
    "online_store": "Online Store",
    "shopify": "Shopify",
    "woocommerce": "WooCommerce",
    "brick_and_mortar": "Brick and Mortar",
    "website": "Website",
}
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- validation


def validate_public_https_url(value: str, field: str) -> str:
    """Strictly public https:// URL: no credentials, no fragment, no local names, no non public IP literals."""
    if len(value) > URL_MAX:
        raise ValueError(f"{field} must be at most {URL_MAX} characters")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in value):
        raise ValueError(f"{field} must be printable ASCII without spaces")
    if "\\" in value:
        raise ValueError(f"{field} must not contain backslashes")
    if not value.lower().startswith("https://"):
        raise ValueError(f"{field} must use https://")
    try:
        parts = urlsplit(value)
        parsed = HttpUrl(value)
    except (ValueError, ValidationError) as exc:
        raise ValueError(f"{field} is not a valid URL") from exc
    if parts.scheme != "https" or parsed.scheme != "https":
        raise ValueError(f"{field} must use https://")
    if "@" in parts.netloc or parsed.username or parsed.password:
        raise ValueError(f"{field} must not contain credentials")
    if parts.fragment or "#" in value:
        raise ValueError(f"{field} must not contain a fragment")
    host = (parts.hostname or "").strip("[]").lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(_LOCAL_HOST_SUFFIXES):
        raise ValueError(f"{field} may not target a local host")
    # Numeric or otherwise unusual host spellings (decimal, octal, hex) that are not plain dotted quads.
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is None and ":" in (parts.hostname or ""):
        raise ValueError(f"{field} has an invalid host")
    if literal is None:
        try:
            import socket

            packed = socket.inet_aton(host)
            literal = ipaddress.IPv4Address(packed)
        except OSError:
            literal = None
        if literal is None and re.fullmatch(r"[0-9a-fx.]+", host) and any(ch.isdigit() for ch in host):
            labels = host.split(".")
            if all(re.fullmatch(r"(0x[0-9a-f]+|[0-9]+)", label or "x") for label in labels):
                raise ValueError(f"{field} may not target a private, loopback, link-local or reserved IP")
    if literal is not None:
        if is_forbidden_ip(literal):
            raise ValueError(f"{field} may not target a private, loopback, link-local or reserved IP")
        return value
    if "." not in host:
        raise ValueError(f"{field} host must be a public domain name")
    labels = host.split(".")
    if not all(label and re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", label) for label in labels):
        raise ValueError(f"{field} has an invalid host")
    return value


def _plain_text(value: str, field: str) -> str:
    if _CONTROL_RE.search(re.sub(r"\s", "", value)):
        raise ValueError(f"{field} must not contain control characters")
    normalized = " ".join(value.split())
    if "<" in normalized or ">" in normalized:
        raise ValueError(f"{field} must be plain text without markup")
    return normalized


def slugify(name: str) -> str:
    """Kebab-case slug from a business name; short or non ASCII names fall back to a safe base."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    base = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")
    base = re.sub(r"-{2,}", "-", base)[:SLUG_MAX].strip("-")
    if len(base) < 3:
        base = f"{base}-merchant".strip("-") if base else "merchant"
    return base[:SLUG_MAX].strip("-")


def _with_suffix(base: str, n: int) -> str:
    suffix = f"-{n}"
    return base[: SLUG_MAX - len(suffix)].strip("-") + suffix


class ShowcaseUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opted_in: bool = False
    business_name: str = Field(min_length=1, max_length=120)
    slug: str | None = Field(default=None, max_length=SLUG_MAX)
    channel_type: Literal["online_store", "shopify", "woocommerce", "brick_and_mortar", "website"]
    website_url: str = Field(min_length=1, max_length=URL_MAX)
    category: Literal["retail", "food-and-drink", "digital-goods", "services", "hospitality", "gaming", "other"]
    short_description: str = Field(max_length=2000)
    city: str | None = Field(default=None, max_length=80)
    country: str | None = Field(default=None, max_length=80)
    logo_url: str | None = Field(default=None, max_length=URL_MAX)
    pay_link_slug: str | None = Field(default=None, max_length=100)

    @field_validator("business_name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = _plain_text(v, "business_name")
        if not v:
            raise ValueError("business_name must not be empty")
        return v

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not SLUG_RE.fullmatch(v):
            raise ValueError(
                "slug must be 3 to 80 characters of lowercase letters, digits and hyphens, "
                "starting and ending with a letter or digit"
            )
        return v

    @field_validator("website_url")
    @classmethod
    def _website(cls, v: str) -> str:
        return validate_public_https_url(v.strip(), "website_url")

    @field_validator("logo_url")
    @classmethod
    def _logo(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_public_https_url(v.strip(), "logo_url")

    @field_validator("short_description")
    @classmethod
    def _description(cls, v: str) -> str:
        v = _plain_text(v, "short_description")
        if not 10 <= len(v) <= 240:
            raise ValueError("short_description must be 10 to 240 characters")
        return v

    @field_validator("city", "country")
    @classmethod
    def _place(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = _plain_text(v, "city or country")
        return v or None

    @field_validator("pay_link_slug")
    @classmethod
    def _pay_link(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower()
        return v or None


class ShowcaseReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=300)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = " ".join(v.split())
        return v or None


# ---------------------------------------------------------------- eligibility


async def eligibility(session: AsyncSession, merchant: Merchant) -> dict[str, Any]:
    email_verified = merchant.email_verified_at is not None
    links = (
        await session.execute(select(PayLink).where(PayLink.merchant_id == merchant.id, PayLink.is_active.is_(True)))
    ).scalars()
    has_active_pay_link = any(link_status(link) == "active" for link in links)
    open_channel = await session.scalar(
        select(func.count())
        .select_from(Channel)
        .where(Channel.merchant_id == merchant.id, Channel.status == ChannelStatus.OPEN)
    )
    has_connected_store = bool(open_channel)
    reasons: list[str] = []
    if not email_verified:
        reasons.append("Verify your email address before joining the showcase.")
    if not (has_active_pay_link or has_connected_store):
        reasons.append("Create at least one active payment link or connect a store before joining the showcase.")
    return {
        "email_verified": email_verified,
        "has_active_pay_link": has_active_pay_link,
        "has_connected_store": has_connected_store,
        "eligible": not reasons,
        "reasons": reasons,
    }


async def _check_pay_link(session: AsyncSession, merchant_id: uuid.UUID, slug: str | None) -> None:
    if slug is None:
        return
    link = await session.scalar(select(PayLink).where(PayLink.slug == slug))
    if link is None or link.merchant_id != merchant_id:
        raise HTTPException(status_code=422, detail="pay_link_slug must be a payment link owned by this merchant")
    if link_status(link) != "active":
        raise HTTPException(status_code=422, detail="pay_link_slug must be an active payment link")


# ---------------------------------------------------------------- serialization


def owner_view(profile: MerchantShowcaseProfile) -> dict[str, Any]:
    return {
        "id": str(profile.id),
        "opted_in": profile.opted_in,
        "status": profile.status,
        "business_name": profile.business_name,
        "slug": profile.slug,
        "channel_type": profile.channel_type,
        "website_url": profile.website_url,
        "category": profile.category,
        "short_description": profile.short_description,
        "city": profile.city,
        "country": profile.country,
        "logo_url": profile.logo_url,
        "pay_link_slug": profile.pay_link_slug,
        "submitted_at": _iso(profile.submitted_at),
        "reviewed_at": _iso(profile.reviewed_at),
        "rejection_reason": profile.rejection_reason,
        "created_at": _iso(profile.created_at),
        "updated_at": _iso(profile.updated_at),
    }


def public_view(profile: MerchantShowcaseProfile) -> dict[str, Any]:
    return {
        "id": str(profile.id),
        "slug": profile.slug,
        "business_name": profile.business_name,
        "channel_type": profile.channel_type,
        "website_url": profile.website_url,
        "category": profile.category,
        "short_description": profile.short_description,
        "city": profile.city,
        "country": profile.country,
        "logo_url": profile.logo_url,
        "pay_link_slug": profile.pay_link_slug,
        "approved_at": _iso(profile.reviewed_at),
    }


async def _owner_payload(session: AsyncSession, merchant: Merchant) -> dict[str, Any]:
    profile = await session.scalar(
        select(MerchantShowcaseProfile).where(MerchantShowcaseProfile.merchant_id == merchant.id)
    )
    return {
        "profile": owner_view(profile) if profile is not None else None,
        "eligibility": await eligibility(session, merchant),
    }


# ---------------------------------------------------------------- slugs


async def _slug_taken(session: AsyncSession, slug: str, merchant_id: uuid.UUID) -> bool:
    owner = await session.scalar(
        select(MerchantShowcaseProfile.merchant_id).where(MerchantShowcaseProfile.slug == slug)
    )
    return owner is not None and owner != merchant_id


async def _auto_slug(session: AsyncSession, base: str, merchant_id: uuid.UUID) -> str:
    candidate = base
    n = 2
    while await _slug_taken(session, candidate, merchant_id):
        candidate = _with_suffix(base, n)
        n += 1
        if n > 10_000:
            candidate = _with_suffix(base, uuid.uuid4().int % 1_000_000)
            break
    return candidate


# ---------------------------------------------------------------- merchant self service


@router.get("/api/merchant/showcase")
async def get_my_showcase(merchant: CurrentMerchant, session: DbSession) -> dict[str, Any]:
    return await _owner_payload(session, merchant)


def _apply_status(
    profile: MerchantShowcaseProfile,
    *,
    created: bool,
    was_opted_in: bool,
    public_changed: bool,
    opted_in: bool,
    now: datetime,
) -> None:
    if not opted_in:
        if created:
            profile.status = "draft"
        return
    if created:
        profile.status = "pending"
        profile.submitted_at = now
        profile.rejection_reason = None
        return
    if profile.status == "approved" and was_opted_in and not public_changed:
        return
    if profile.status == "pending" and was_opted_in and not public_changed:
        return
    profile.status = "pending"
    profile.submitted_at = now
    profile.rejection_reason = None


@router.put("/api/merchant/showcase")
async def put_my_showcase(
    body: ShowcaseUpsert, merchant: CurrentMerchant, session: DbSession, redis: RedisDep
) -> dict[str, Any]:
    await enforce_rate_limit(redis, RATE_LIMIT_SHOWCASE_UPDATE, f"merchant:{merchant.id}")
    if body.opted_in:
        elig = await eligibility(session, merchant)
        if not elig["eligible"]:
            raise HTTPException(status_code=422, detail=" ".join(elig["reasons"]))
    await _check_pay_link(session, merchant.id, body.pay_link_slug)

    for attempt in range(5):
        try:
            return await _upsert(session, merchant, body)
        except IntegrityError:
            await session.rollback()
            if body.slug is not None and await _slug_taken(session, body.slug, merchant.id):
                raise HTTPException(status_code=409, detail="slug is already taken") from None
            if attempt == 4:
                break
    raise HTTPException(status_code=409, detail="could not save the profile, please retry")


async def _upsert(session: AsyncSession, merchant: Merchant, body: ShowcaseUpsert) -> dict[str, Any]:
    now = _now()
    # Serialize concurrent writes of one merchant on the merchant row, then lock the profile row.
    await session.execute(select(Merchant.id).where(Merchant.id == merchant.id).with_for_update())
    profile = await session.scalar(
        select(MerchantShowcaseProfile)
        .where(MerchantShowcaseProfile.merchant_id == merchant.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    created = profile is None
    if body.slug is not None:
        if await _slug_taken(session, body.slug, merchant.id):
            raise HTTPException(status_code=409, detail="slug is already taken")
        slug = body.slug
    elif profile is not None:
        slug = profile.slug
    else:
        slug = await _auto_slug(session, slugify(body.business_name), merchant.id)

    values: dict[str, Any] = {
        "business_name": body.business_name,
        "slug": slug,
        "channel_type": body.channel_type,
        "website_url": body.website_url,
        "category": body.category,
        "short_description": body.short_description,
        "city": body.city,
        "country": body.country,
        "logo_url": body.logo_url,
        "pay_link_slug": body.pay_link_slug,
    }
    if profile is None:
        profile = MerchantShowcaseProfile(merchant_id=merchant.id, opted_in=False, status="draft", **values)
        session.add(profile)
        was_opted_in = False
        public_changed = True
    else:
        was_opted_in = profile.opted_in
        public_changed = any(getattr(profile, field) != values[field] for field in PUBLIC_FIELDS)
        for field, value in values.items():
            setattr(profile, field, value)
    _apply_status(
        profile,
        created=created,
        was_opted_in=was_opted_in,
        public_changed=public_changed,
        opted_in=body.opted_in,
        now=now,
    )
    profile.opted_in = body.opted_in
    await session.flush()
    await session.commit()
    return await _owner_payload(session, merchant)


# ---------------------------------------------------------------- public listing


def _public_base() -> Select[tuple[MerchantShowcaseProfile]]:
    return (
        select(MerchantShowcaseProfile)
        .join(Merchant, Merchant.id == MerchantShowcaseProfile.merchant_id)
        .where(
            MerchantShowcaseProfile.opted_in.is_(True),
            MerchantShowcaseProfile.status == "approved",
            Merchant.email_verified_at.is_not(None),
            Merchant.is_active.is_(True),
        )
    )


def _blank_to_none(value: str | None) -> str | None:
    """None for a missing, empty or whitespace only query string; the stripped value otherwise."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/v1/merchants")
async def list_public_merchants(
    session: DbSession,
    category: Annotated[str | None, Query(max_length=32)] = None,
    channel_type: Annotated[str | None, Query(max_length=32)] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> dict[str, Any]:
    # Empty or whitespace only filters mean "no filter" (never 422 unknown category).
    category = _blank_to_none(category)
    channel_type = _blank_to_none(channel_type)
    q = _blank_to_none(q)
    if category is not None and category not in SHOWCASE_CATEGORIES:
        raise HTTPException(status_code=422, detail="unknown category")
    if channel_type is not None and channel_type not in SHOWCASE_CHANNEL_TYPES:
        raise HTTPException(status_code=422, detail="unknown channel_type")

    stmt = _public_base()
    if category is not None:
        stmt = stmt.where(MerchantShowcaseProfile.category == category)
    if channel_type is not None:
        stmt = stmt.where(MerchantShowcaseProfile.channel_type == channel_type)
    if q is not None and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        stmt = stmt.where(
            or_(
                MerchantShowcaseProfile.business_name.ilike(pattern, escape="\\"),
                MerchantShowcaseProfile.short_description.ilike(pattern, escape="\\"),
                MerchantShowcaseProfile.city.ilike(pattern, escape="\\"),
                MerchantShowcaseProfile.country.ilike(pattern, escape="\\"),
            )
        )
    counted = stmt.where(public_merchants())
    total = await session.scalar(select(func.count()).select_from(counted.order_by(None).subquery()))
    rows = (
        await session.scalars(
            stmt.order_by(MerchantShowcaseProfile.reviewed_at.desc().nulls_last(), MerchantShowcaseProfile.slug.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    visible = _public_base().where(public_merchants()).subquery()
    cat_rows: dict[str, int] = {
        str(key): int(count)
        for key, count in (
            await session.execute(select(visible.c.category, func.count()).group_by(visible.c.category))
        ).all()
    }
    chan_rows: dict[str, int] = {
        str(key): int(count)
        for key, count in (
            await session.execute(select(visible.c.channel_type, func.count()).group_by(visible.c.channel_type))
        ).all()
    }
    return {
        "merchants": [public_view(row) for row in rows],
        "total": int(total or 0),
        "categories": [
            {"slug": slug, "label": CATEGORY_LABELS[slug], "count": int(cat_rows.get(slug, 0))}
            for slug in SHOWCASE_CATEGORIES
        ],
        "channel_types": [
            {"slug": slug, "label": CHANNEL_TYPE_LABELS[slug], "count": int(chan_rows.get(slug, 0))}
            for slug in SHOWCASE_CHANNEL_TYPES
        ],
    }


# ---------------------------------------------------------------- admin moderation


def _require_admin(merchant: Merchant) -> None:
    if not is_upstream_admin(merchant.id, get_settings()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin access required")


async def _admin_item(session: AsyncSession, profile: MerchantShowcaseProfile, owner: Merchant) -> dict[str, Any]:
    elig = await eligibility(session, owner)
    item = owner_view(profile)
    item.update(
        {
            "merchant_email": owner.email,
            "email_verified": elig["email_verified"],
            "has_active_pay_link": elig["has_active_pay_link"],
            "has_connected_store": elig["has_connected_store"],
            "eligible": elig["eligible"],
            "reviewed_by_merchant_id": (
                str(profile.reviewed_by_merchant_id) if profile.reviewed_by_merchant_id else None
            ),
        }
    )
    return item


@router.get("/api/admin/merchants/showcase")
async def admin_list_showcase(
    merchant: CurrentMerchant,
    session: DbSession,
    status_filter: Annotated[Literal["pending", "approved", "rejected", "all"], Query(alias="status")] = "pending",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    _require_admin(merchant)
    stmt = select(MerchantShowcaseProfile, Merchant).join(Merchant, Merchant.id == MerchantShowcaseProfile.merchant_id)
    if status_filter != "all":
        stmt = stmt.where(MerchantShowcaseProfile.status == status_filter)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (
        await session.execute(
            stmt.order_by(
                MerchantShowcaseProfile.submitted_at.asc().nulls_last(), MerchantShowcaseProfile.created_at.asc()
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return {
        "status": status_filter,
        "total": int(total or 0),
        "profiles": [await _admin_item(session, profile, owner) for profile, owner in rows],
    }


async def apply_review(
    session: AsyncSession,
    profile: MerchantShowcaseProfile,
    *,
    decision: str,
    reason: str | None,
    reviewer_id: uuid.UUID | None,
) -> None:
    now = _now()
    if decision == "approve":
        owner = await session.get(Merchant, profile.merchant_id)
        if owner is None:
            raise HTTPException(status_code=404, detail="merchant not found")
        elig = await eligibility(session, owner)
        if not elig["eligible"]:
            raise HTTPException(status_code=422, detail="merchant is not eligible: " + " ".join(elig["reasons"]))
        profile.status = "approved"
        profile.rejection_reason = None
    else:
        if not reason:
            raise HTTPException(status_code=422, detail="reason is required when rejecting")
        profile.status = "rejected"
        profile.rejection_reason = reason[:300]
    profile.reviewed_at = now
    profile.reviewed_by_merchant_id = reviewer_id


@router.post("/api/admin/merchants/showcase/{profile_id}/review")
async def admin_review_showcase(
    profile_id: uuid.UUID, body: ShowcaseReview, merchant: CurrentMerchant, session: DbSession
) -> dict[str, Any]:
    _require_admin(merchant)
    profile = await session.scalar(
        select(MerchantShowcaseProfile).where(MerchantShowcaseProfile.id == profile_id).with_for_update()
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="showcase profile not found")
    if body.decision == "reject" and not body.reason:
        raise HTTPException(status_code=422, detail="reason is required when rejecting")
    await apply_review(session, profile, decision=body.decision, reason=body.reason, reviewer_id=merchant.id)
    await session.commit()
    await session.refresh(profile)
    owner = await session.get(Merchant, profile.merchant_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="merchant not found")
    return {"profile": await _admin_item(session, profile, owner)}
