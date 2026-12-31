"""Merchant-facing REST API (`/v1/*`) and the public directory/quote routes."""

import asyncio
import base64
import binascii
import csv
import hashlib
import io
import json
import logging
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Final, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import Date, cast, desc, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent_listings import (
    apply_agent_update,
    buyer_visible_listing,
    hidden_agent_slugs,
    public_agent_fields,
    stored_agent,
)
from app.bazaar import endpoint_bazaar
from app.catalog_schemas import listing_example_url, listing_input_schema
from app.channel_gateway import listing_channel_price_sompi
from app.config import SOMPI_PER_KAS, X402_SCHEME, Settings, get_settings
from app.deps import RateProvider, get_db_session, get_http_client, get_oracle, get_redis, get_sessionmaker
from app.fees import (
    FEE_MIN_SOMPI,
    KASRELAY_FEE_BPS,
    MIN_VAULT_CLOSE_SOMPI,
    X402_FEE_BPS_V2,
    is_kasrelay_endpoint,
    kasrelay_settlement_route,
)
from app.listing_guard import (
    check_listing_eligibility,
    check_public_listing_upstream,
    settled_payment_stats,
)
from app.models import (
    Endpoint,
    EndpointDispute,
    Merchant,
    PriceCurrency,
    PrivateHdXpubUse,
    SellerReputation,
    Settlement,
    SettlementStatus,
)
from app.node_health import load_node_health, node_health_for
from app.openapi_import import (
    SLUG_MAX_LENGTH,
    OpenApiImportError,
    ParsedOperation,
    allocate_slug,
    document_info,
    document_servers,
    endpoint_name,
    fetch_document,
    load_document,
    parse_operations,
    proxy_suffix,
    slug_base,
    upstream_url_for,
)
from app.oracle import OracleUnavailableError
from app.pricing_abuse import (
    PriceChangeCooldownError,
    PriceOracleUnavailableError,
    effective_price_sompi,
    format_iso_utc,
    is_endpoint_circuit_broken,
    record_and_guard_price_change,
)
from app.private402 import (
    PrivateConfigError,
    check_private_config,
    hd_xpub_identity,
    pay_to_mode_for,
    private402_metadata,
)
from app.private_hd import PrivateAddressError, allocate_derived_address, uses_derived_addresses
from app.proxy import issue_payment_challenge, prepaid_only_error
from app.receipts import published_keys
from app.reputation import load_reputation
from app.schemas import (
    OPENAPI_MAX_DOCUMENT_BYTES,
    PREPAID_SCHEME,
    PROXY_PATH_PREFIX,
    SLUG_RE,
    TAX_CSV_COLUMNS,
    TRIAL_SCHEME,
    AgentRole,
    AuthChallenge,
    AuthChallengeRequest,
    AuthVerifyRequest,
    CatalogEndpoint,
    CatalogPage,
    DailyRevenue,
    DirectoryEntry,
    DirectoryManifest,
    EndpointCreate,
    EndpointRead,
    EndpointRevenue,
    EndpointUpdate,
    KasRelayHealthStatus,
    KasRelayManifest,
    KasRelayManifestNode,
    KasRelayNodeHealthSummary,
    KasRelayPaymentMode,
    MerchantAnalytics,
    MerchantCreate,
    MerchantCreated,
    MerchantRead,
    MerchantUpdate,
    NodeHealth,
    OpenApiImportCreated,
    OpenApiImportPreview,
    OpenApiImportRequest,
    OpenApiOperationPreview,
    PublicLatestSettlement,
    QuoteResponse,
    Reputation,
    SellerInfo,
    SessionIssued,
    SettlementRead,
    TaxReportRow,
    X402ErrorBody,
    check_channel_price_sompi,
    check_on_chain_price,
    kas_to_sompi_exact,
    min_price_sompi,
    sompi_to_kas,
    usd_micros_to_usd,
)
from app.security import (
    AUTH_CHALLENGE_TTL_SECONDS,
    RATE_LIMIT_AUTH_CHALLENGE,
    RATE_LIMIT_AUTH_VERIFY,
    RATE_LIMIT_CREATE_MERCHANT,
    RATE_LIMIT_UNPAID_PROXY,
    SESSION_TOKEN_PREFIX,
    UpstreamTargetForbiddenError,
    auth_challenge_key,
    check_upstream_target,
    consume_wallet_proof,
    create_session,
    encrypt_headers,
    generate_api_key,
    get_bearer_token,
    get_current_merchant,
    hash_api_key,
    limit_by_ip,
    new_auth_challenge,
    revoke_all_sessions,
    revoke_session,
    validate_upstream_headers,
)
from app.statement import (
    STATEMENT_OFFSET_MAX,
    STATEMENT_PAGE_DEFAULT,
    STATEMENT_PAGE_MAX,
    OperatorStatement,
    OperatorStatementQuery,
    StatementDataError,
    load_operator_statement,
)
from app.walletless_auth import build_merchant_read
from app.webhooks import endpoint_event_data, enqueue_event

logger = logging.getLogger("kasgate.api")

router = APIRouter(prefix="/v1")

DIRECTORY_CACHE_KEY = "kasgate:directory:v4"
DIRECTORY_CACHE_TTL_SECONDS = 30
DIRECTORY_MAX_ENTRIES = 1000
MAX_KAS_FILTER = 1_000_000
DEFAULT_ANALYTICS_WINDOW_DAYS = 30
MAX_SLUG_ATTEMPTS = 8
SLUG_BASE_MAX_LENGTH = 55
CSV_CHUNK_ROWS = 500
OPENAPI_IMPORT_MAX_REQUEST_BYTES = 2 * OPENAPI_MAX_DOCUMENT_BYTES + 256 * 1024

_NON_SLUG_CHARS = re.compile(r"[^a-z0-9]+")

CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
DbSession = Annotated[AsyncSession, Depends(get_db_session)]


# ---------------------------------------------------------------- helpers


def slugify(value: str) -> str:
    return _NON_SLUG_CHARS.sub("-", value.lower()).strip("-")


def generate_slug(name: str) -> str:
    base = slugify(name)[:SLUG_BASE_MAX_LENGTH].strip("-") or "endpoint"
    return f"{base}-{secrets.token_hex(3)}"


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def resolve_period(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    period_end = _as_utc(end) if end is not None else datetime.now(UTC)
    period_start = _as_utc(start) if start is not None else period_end - timedelta(days=DEFAULT_ANALYTICS_WINDOW_DAYS)
    if period_start >= period_end:
        raise HTTPException(status_code=422, detail="start must be before end")
    return period_start, period_end


def _headers_or_422(headers: dict[str, str]) -> bytes | None:
    try:
        return encrypt_headers(validate_upstream_headers(headers))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _listing_allowed_or_403(requested_listed: bool | None) -> None:
    if requested_listed is True and not get_settings().allow_public_self_listing:
        raise HTTPException(
            status_code=403,
            detail="public directory listing is admin-approved only on this network",
        )


def _upstream_target_or_422(url: str, merchant: Merchant) -> None:
    """N6: no upstream at the gateway's own origin / hostnames / IPs or any internal /_* path (unless admin-flagged)."""
    try:
        check_upstream_target(url, merchant.id)
    except UpstreamTargetForbiddenError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _owned_endpoint(
    session: AsyncSession, merchant: Merchant, endpoint_id: uuid.UUID, *, for_update: bool = False
) -> Endpoint:
    statement = select(Endpoint).where(Endpoint.id == endpoint_id, Endpoint.merchant_id == merchant.id)
    if for_update:
        # Row lock serializes concurrent price updates so cooldown checks and history stay consistent
        # (SELECT ... FOR UPDATE on PostgreSQL; a no-op on SQLite).
        statement = statement.with_for_update().execution_options(populate_existing=True)
    endpoint = (await session.execute(statement)).scalar_one_or_none()
    if endpoint is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="endpoint not found")
    return endpoint


# ---------------------------------------------------------------- merchants


async def _issue_session(redis: Redis, merchant_id: uuid.UUID) -> tuple[str, datetime]:
    try:
        return await create_session(redis, merchant_id)
    except RedisError as exc:
        logger.exception("could not store session")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="sessions are temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from exc


async def _rotate_api_key(session: AsyncSession, redis: Redis, merchant: Merchant) -> MerchantCreated:
    """Revoke ALL sessions, replace the API key (the old one stops working at once), return it with a new session."""
    api_key = generate_api_key()
    try:
        await revoke_all_sessions(redis, merchant.id)  # every old session dies before the new key and session exist
    except RedisError as exc:
        logger.exception("could not revoke sessions")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="sessions are temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from exc
    token, expires_at = await _issue_session(redis, merchant.id)
    merchant.api_key_hash = hash_api_key(api_key)
    await session.commit()
    await session.refresh(merchant)
    return MerchantCreated(
        merchant=await build_merchant_read(session, merchant),
        api_key=api_key,
        session_token=token,
        expires_at=expires_at,
    )


REGISTRATION_FAILED_DETAIL = "registration failed: invalid challenge or signature"


@router.post(
    "/merchants",
    status_code=status.HTTP_201_CREATED,
    response_model=MerchantCreated,
    tags=["merchants"],
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_CREATE_MERCHANT))],
)
async def create_merchant(
    payload: MerchantCreate, session: DbSession, redis: Annotated[Redis, Depends(get_redis)]
) -> MerchantCreated:
    # The wallet proof comes first: only the owner of the address can learn whether it is already registered.
    proven = await consume_wallet_proof(
        redis,
        purpose="register",
        address=payload.kaspa_address,
        challenge=payload.challenge,
        public_key=payload.public_key,
        signature=payload.signature,
    )
    if not proven:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=REGISTRATION_FAILED_DETAIL)
    email = str(payload.email).lower() if payload.email is not None else None
    if await session.scalar(select(Merchant.id).where(Merchant.kaspa_address == payload.kaspa_address)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="a merchant with this Kaspa address already exists"
        )
    if email is not None and await session.scalar(select(Merchant.id).where(Merchant.email == email)) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="a merchant with this email already exists")
    api_key = generate_api_key()
    merchant_id = uuid.uuid4()
    # The session goes in first: once the merchant row is committed the one-time api_key must reach the caller.
    token, expires_at = await _issue_session(redis, merchant_id)
    merchant = Merchant(
        id=merchant_id,
        kaspa_address=payload.kaspa_address,
        display_name=payload.display_name,
        email=email,
        contact_handle=payload.contact_handle,
        api_key_hash=hash_api_key(api_key),
    )
    session.add(merchant)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="a merchant with this Kaspa address or email already exists",
        ) from exc
    await session.refresh(merchant)
    return MerchantCreated(
        merchant=await build_merchant_read(session, merchant),
        api_key=api_key,
        session_token=token,
        expires_at=expires_at,
    )


@router.get(
    "/merchants/me",
    response_model=MerchantRead,
    tags=["merchants"],
    description=(
        "The authenticated merchant and its settings. refund_basis_default is usd_value or kas_amount; "
        "the default is kas_amount."
    ),
)
async def read_current_merchant(merchant: CurrentMerchant, session: DbSession) -> MerchantRead:
    return await build_merchant_read(session, merchant)


@router.patch("/merchants/me", response_model=MerchantRead, tags=["merchants"])
async def update_current_merchant(
    payload: MerchantUpdate, merchant: CurrentMerchant, session: DbSession
) -> MerchantRead:
    """CONTRACT v2.13: change the display name and/or the default prepaid credit expiry (null = never expires).

    A new expiry policy is never applied retroactively: it is set on a buyer's balance by their next deposit.

    refund_basis_default accepts usd_value or kas_amount; the default is kas_amount. Any other value returns 422.
    """
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(merchant, field, value)
    session.add(merchant)
    await session.commit()
    await session.refresh(merchant)
    return await build_merchant_read(session, merchant)


@router.post("/merchants/me/rotate-key", response_model=MerchantCreated, tags=["merchants"])
async def rotate_key(
    merchant: CurrentMerchant, session: DbSession, redis: Annotated[Redis, Depends(get_redis)]
) -> MerchantCreated:
    return await _rotate_api_key(session, redis, merchant)


# ---------------------------------------------------------------- wallet-signature login


LOGIN_FAILED_DETAIL = "login failed: invalid address, challenge or signature"


def _login_failed() -> HTTPException:
    """The single response for every way a login can fail, so callers cannot tell the causes apart."""
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=LOGIN_FAILED_DETAIL)


@router.post(
    "/auth/challenge",
    response_model=AuthChallenge,
    tags=["auth"],
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_AUTH_CHALLENGE))],
)
async def auth_challenge(payload: AuthChallengeRequest, redis: Annotated[Redis, Depends(get_redis)]) -> AuthChallenge:
    """Always 200, even for unknown addresses, so it cannot be used to find out who is registered."""
    challenge = new_auth_challenge(payload.purpose, payload.kaspa_address)
    try:
        await redis.set(
            auth_challenge_key(challenge.purpose, challenge.address, challenge.nonce),
            challenge.message,
            ex=AUTH_CHALLENGE_TTL_SECONDS,
        )
    except RedisError as exc:
        logger.exception("could not store auth challenge")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="login is temporarily unavailable"
        ) from exc
    return AuthChallenge(kaspa_address=challenge.address, challenge=challenge.message, expires_at=challenge.expires_at)


@router.post(
    "/auth/verify",
    response_model=SessionIssued,
    tags=["auth"],
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_AUTH_VERIFY))],
)
async def auth_verify(
    payload: AuthVerifyRequest, session: DbSession, redis: Annotated[Redis, Depends(get_redis)]
) -> SessionIssued:
    """Exchange a signed `login` challenge for a `kgs_` dashboard session. The API key is NOT rotated."""
    # Every check runs (and the challenge is always consumed) regardless of earlier failures, so the work done
    # and the response are identical for unknown addresses, bad challenges and bad signatures.
    proven = await consume_wallet_proof(
        redis,
        purpose="login",
        address=payload.kaspa_address,
        challenge=payload.challenge,
        public_key=payload.public_key,
        signature=payload.signature,
    )
    merchant = (
        await session.execute(select(Merchant).where(Merchant.kaspa_address == payload.kaspa_address))
    ).scalar_one_or_none()
    if merchant is None or not proven:
        raise _login_failed()
    if not merchant.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="merchant account is disabled")
    try:
        token, expires_at = await create_session(redis, merchant.id)
    except RedisError as exc:
        logger.exception("could not store session")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="login is temporarily unavailable"
        ) from exc
    return SessionIssued(
        merchant=await build_merchant_read(session, merchant), session_token=token, expires_at=expires_at
    )


@router.delete(
    "/auth/session",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["auth"],
    responses={400: {"description": "the caller used an API key, not a dashboard session"}},
)
async def auth_logout(
    merchant: CurrentMerchant,
    token: Annotated[str, Depends(get_bearer_token)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> Response:
    """Log out the `kgs_` session in the Authorization header; other sessions and the API key are untouched.

    An API key is not a session, so there is nothing to log out: that is a 400 pointing at rotate-key, which is how
    a `kg_` key is revoked.
    """
    if not token.startswith(SESSION_TOKEN_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "logout needs a dashboard session (kgs_...); revoke an API key with POST /v1/merchants/me/rotate-key"
            ),
        )
    try:
        await revoke_session(redis, merchant.id, token)
    except RedisError as exc:
        logger.exception("could not revoke session")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="sessions are temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Serialises xpub uniqueness checks across concurrent endpoint writes (transaction-scoped advisory lock).
_HD_XPUB_LOCK_KEY: Final = 0x4B47_4844


def _hd_identity_or_none(xpub: str) -> bytes | None:
    try:
        return hd_xpub_identity(xpub)
    except ValueError:
        return None


async def _record_hd_xpub(session: AsyncSession, xpub: str, endpoint_id: uuid.UUID) -> None:
    """Permanently record `xpub` for `endpoint_id` (a no-op when it is already recorded; never reassigns)."""
    await session.execute(
        pg_insert(PrivateHdXpubUse)
        .values(identity=hd_xpub_identity(xpub), endpoint_id=endpoint_id)
        .on_conflict_do_nothing(index_elements=[PrivateHdXpubUse.identity])
    )


async def _record_hd_xpub_uses(session: AsyncSession) -> None:
    """Record every xpub currently stored on an endpoint (including deleted ones) that is not recorded yet, for
    endpoints written outside the API. Never changes an existing record."""
    rows = await session.execute(
        select(Endpoint.id, Endpoint.private_hd_xpub).where(Endpoint.private_hd_xpub.is_not(None))
    )
    for endpoint_id, stored in rows:
        if stored is not None and _hd_identity_or_none(stored) is not None:
            await _record_hd_xpub(session, stored, endpoint_id)


async def _check_hd_xpub_unused(session: AsyncSession, xpub: str, *, exclude_id: uuid.UUID | None = None) -> None:
    """kasgate-private-402-v1: one account xpub belongs to one endpoint, for good. Two endpoints with the same xpub
    would hand out the same derived addresses. kpub and ktub forms of one key count as the same. The permanent record
    `private_hd_xpub_uses` keeps an identity reserved for the endpoint that first saved it, even after that endpoint
    cleared or replaced it or was deleted, so it can never restart at index 0 elsewhere. The endpoint that saved it may
    save it again and continues from its own `private_hd_next_index`. Raises PrivateConfigError (422
    private_hd_xpub_invalid)."""
    await session.execute(select(func.pg_advisory_xact_lock(_HD_XPUB_LOCK_KEY)))
    await _record_hd_xpub_uses(session)
    identity = hd_xpub_identity(xpub)
    rows = await session.execute(
        select(Endpoint.id, Endpoint.private_hd_xpub).where(Endpoint.private_hd_xpub.is_not(None))
    )
    taken = any(
        stored is not None
        and not (exclude_id is not None and endpoint_id == exclude_id)
        and _hd_identity_or_none(stored) == identity
        for endpoint_id, stored in rows
    )
    owner = (
        await session.execute(select(PrivateHdXpubUse.endpoint_id).where(PrivateHdXpubUse.identity == identity))
    ).scalar_one_or_none()
    if taken or (owner is not None and owner != exclude_id):
        raise PrivateConfigError(
            "private_hd_xpub_invalid",
            "private_hd_xpub is already used by another endpoint; use a separate account key",
        )


# ---------------------------------------------------------------- endpoints


@router.post("/endpoints", status_code=status.HTTP_201_CREATED, response_model=EndpointRead, tags=["endpoints"])
async def create_endpoint(
    payload: EndpointCreate,
    merchant: CurrentMerchant,
    session: DbSession,
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> EndpointRead:
    if merchant.kaspa_address is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "kaspa_payout_required",
                "message": "a Kaspa payout address is required to create GateKeeper 402 endpoints",
            },
        )
    check_private_config(
        enabled=payload.private_402_enabled,
        pubkey=payload.private_pubkey,
        hd_xpub=payload.private_hd_xpub,
        network=get_settings().kaspa_network,
        price_currency=payload.price_currency,
        pricing_mode=payload.pricing_mode,
    )
    if payload.private_hd_xpub is not None:
        await _check_hd_xpub_unused(session, payload.private_hd_xpub)
    _listing_allowed_or_403(payload.is_public_listed)
    profile_only = payload.listing_type == "agent" and payload.upstream_url is None
    if not profile_only:
        _upstream_target_or_422(str(payload.upstream_url), merchant)
    if payload.is_public_listed:
        await check_listing_eligibility(session, merchant.id, new_listings=1)
        if not profile_only:
            await check_public_listing_upstream(http_client, str(payload.upstream_url), merchant.id)
    encrypted = _headers_or_422(payload.upstream_headers)
    explicit_slug = payload.slug
    for _ in range(1 if explicit_slug else MAX_SLUG_ATTEMPTS):
        endpoint = Endpoint(
            merchant_id=merchant.id,
            slug=explicit_slug or generate_slug(payload.name),
            name=payload.name,
            description=payload.description,
            category=payload.category,
            listing_type=payload.listing_type,
            agent_details=stored_agent(payload.agent) if payload.agent is not None else None,
            agent_roles=list(payload.agent_roles),
            pricing_mode=payload.pricing_mode,
            unit=payload.unit,
            price_per_unit_sompi=(
                None if payload.price_per_unit_kas is None else kas_to_sompi_exact(payload.price_per_unit_kas)
            ),
            max_units_per_call=payload.max_units_per_call,
            upstream_url="" if profile_only else str(payload.upstream_url),
            upstream_headers_encrypted=encrypted,
            price_currency=payload.price_currency,
            price_sompi=payload.price_sompi if payload.price_currency is PriceCurrency.KAS else None,
            price_usd_micros=payload.price_usd_micros if payload.price_currency is PriceCurrency.USD else None,
            allowed_methods=list(payload.allowed_methods),
            is_public_listed=payload.is_public_listed,
            prepaid_only=payload.prepaid_only,
            channels_enabled=payload.channels_enabled,
            channel_price_sompi=payload.channel_price_sompi,
            free_trial_calls=payload.free_trial_calls,
            trial_daily_cap=payload.trial_daily_cap,
            prepaid_expiry_days=payload.prepaid_expiry_days,
            private_402_enabled=payload.private_402_enabled,
            private_pubkey=payload.private_pubkey,
            private_hd_xpub=payload.private_hd_xpub,
        )
        session.add(endpoint)
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            if explicit_slug:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="slug is already taken") from exc
            continue
        if endpoint.private_hd_xpub is not None:
            await _record_hd_xpub(session, endpoint.private_hd_xpub, endpoint.id)
        await enqueue_event(
            session,
            merchant_id=merchant.id,
            event_type="endpoint.created",
            data=endpoint_event_data(endpoint),
            source_id=str(endpoint.id),
        )
        await session.commit()
        await session.refresh(endpoint)
        return EndpointRead.model_validate(endpoint)
    if explicit_slug:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="slug is already taken")
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="could not allocate a unique slug")


async def _reads_with_node_health(redis: Redis, endpoints: list[Endpoint]) -> list[EndpointRead]:
    """EndpointRead with `node_health` (same shape and semantics as the catalog; null for non kaspa-node endpoints)."""
    health = await load_node_health(redis, [e.slug for e in endpoints if "kaspa-node" in e.agent_roles])
    return [
        EndpointRead.model_validate(endpoint).model_copy(
            update={"node_health": node_health_for(endpoint.agent_roles, endpoint.slug, health)}
        )
        for endpoint in endpoints
    ]


@router.get("/endpoints", response_model=list[EndpointRead], tags=["endpoints"])
async def list_endpoints(
    merchant: CurrentMerchant, session: DbSession, redis: Annotated[Redis, Depends(get_redis)]
) -> list[EndpointRead]:
    rows = list(
        (
            await session.execute(
                select(Endpoint).where(Endpoint.merchant_id == merchant.id).order_by(Endpoint.created_at, Endpoint.id)
            )
        ).scalars()
    )
    return await _reads_with_node_health(redis, rows)


@router.get("/endpoints/{endpoint_id}", response_model=EndpointRead, tags=["endpoints"])
async def read_endpoint(
    endpoint_id: uuid.UUID, merchant: CurrentMerchant, session: DbSession, redis: Annotated[Redis, Depends(get_redis)]
) -> EndpointRead:
    (read,) = await _reads_with_node_health(redis, [await _owned_endpoint(session, merchant, endpoint_id)])
    return read


_NON_NULLABLE_UPDATE_FIELDS = frozenset(
    {
        "name",
        "listing_type",
        "agent",
        "visibility",
        "upstream_url",
        "upstream_headers",
        "allowed_methods",
        "is_active",
        "is_public_listed",
        "prepaid_only",
        "free_trial_calls",
        "trial_daily_cap",
        "agent_roles",
        "unit",
        "price_per_unit_kas",
        "max_units_per_call",
        "private_402_enabled",
    }
)
_METERED_UPDATE_FIELDS = frozenset({"unit", "price_per_unit_kas", "max_units_per_call"})


def _apply_metered_update(endpoint: Endpoint, changes: dict[str, Any]) -> None:
    """Edit a metered endpoint's unit price terms and re-derive its maximum charge (`price_sompi`)."""
    if endpoint.pricing_mode != "metered" or endpoint.price_per_unit_sompi is None:
        raise HTTPException(
            status_code=422, detail="unit, price_per_unit_kas and max_units_per_call apply to metered endpoints only"
        )
    if "unit" in changes:
        endpoint.unit = changes.pop("unit")
    if "price_per_unit_kas" in changes:
        endpoint.price_per_unit_sompi = kas_to_sompi_exact(changes.pop("price_per_unit_kas"))
    if "max_units_per_call" in changes:
        endpoint.max_units_per_call = changes.pop("max_units_per_call")
    endpoint.price_sompi = endpoint.price_per_unit_sompi * (endpoint.max_units_per_call or 1)


_PRICE_UPDATE_FIELDS = frozenset({"price_currency", "price_sompi", "price_usd_micros"})


def _apply_price_update(endpoint: Endpoint, changes: dict[str, Any]) -> None:
    """Merge price fields into `endpoint` so the row always satisfies `price_matches_currency`."""
    if "price_currency" in changes and changes["price_currency"] is None:
        raise HTTPException(status_code=422, detail="fields cannot be null: price_currency")
    currency = changes.get("price_currency", endpoint.price_currency)
    if currency is PriceCurrency.KAS:
        sompi = changes.get("price_sompi", endpoint.price_sompi)
        if sompi is None:
            raise HTTPException(status_code=422, detail="price_sompi is required when price_currency is KAS")
        endpoint.price_currency = PriceCurrency.KAS
        endpoint.price_sompi = sompi
        endpoint.price_usd_micros = None
    else:
        micros = changes.get("price_usd_micros", endpoint.price_usd_micros)
        if micros is None:
            raise HTTPException(status_code=422, detail="price_usd_micros is required when price_currency is USD")
        endpoint.price_currency = PriceCurrency.USD
        endpoint.price_usd_micros = micros
        endpoint.price_sompi = None
    for field in _PRICE_UPDATE_FIELDS:
        changes.pop(field, None)


@router.patch("/endpoints/{endpoint_id}", response_model=EndpointRead, tags=["endpoints"])
async def update_endpoint(
    endpoint_id: uuid.UUID,
    payload: EndpointUpdate,
    merchant: CurrentMerchant,
    session: DbSession,
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    redis: Annotated[Redis, Depends(get_redis)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> EndpointRead | JSONResponse:
    endpoint = await _owned_endpoint(session, merchant, endpoint_id, for_update=True)
    previous_hd_xpub = endpoint.private_hd_xpub
    previous_upstream_url = endpoint.upstream_url
    previous_price_currency = endpoint.price_currency
    previous_price_sompi = endpoint.price_sompi
    previous_price_usd_micros = endpoint.price_usd_micros
    changes: dict[str, Any] = payload.model_dump(exclude_unset=True)
    was_public = endpoint.is_public_listed and endpoint.is_active
    changed_fields = sorted(changes)
    nulled = sorted(name for name in _NON_NULLABLE_UPDATE_FIELDS if name in changes and changes[name] is None)
    if nulled:
        raise HTTPException(status_code=422, detail=f"fields cannot be null: {', '.join(nulled)}")
    if endpoint.listing_type == "agent" or changes.keys() & {"listing_type", "agent", "visibility"}:
        apply_agent_update(endpoint, changes)
    if endpoint.pricing_mode == "metered" and (
        changes.keys() & _PRICE_UPDATE_FIELDS or changes.get("prepaid_only", True) is False
    ):
        raise HTTPException(
            status_code=422,
            detail="a metered endpoint is prepaid-only and priced by price_per_unit_kas * max_units_per_call",
        )
    if changes.keys() & _METERED_UPDATE_FIELDS:
        _apply_metered_update(endpoint, changes)
    if changes.keys() & _PRICE_UPDATE_FIELDS:
        _apply_price_update(endpoint, changes)
    if "upstream_headers" in changes:
        endpoint.upstream_headers_encrypted = _headers_or_422(changes.pop("upstream_headers"))
    if "is_public_listed" in changes:
        _listing_allowed_or_403(changes["is_public_listed"])
    if "upstream_url" in changes:
        _upstream_target_or_422(str(payload.upstream_url), merchant)
        endpoint.upstream_url = str(payload.upstream_url)
        changes.pop("upstream_url")
    for field, value in changes.items():
        setattr(endpoint, field, value)
    # Anti-spam guardrails apply when an endpoint becomes an active public listing, and the upstream checks apply
    # again when the upstream URL of a public listing changes. Editing an already-public listing never hits the cap.
    will_public = endpoint.is_public_listed and endpoint.is_active
    if will_public and not was_public:
        await check_listing_eligibility(session, merchant.id, new_listings=1, exclude_endpoint_id=endpoint.id)
    profile_only = endpoint.listing_type == "agent" and not endpoint.upstream_url
    if will_public and not profile_only and (not was_public or endpoint.upstream_url != previous_upstream_url):
        await check_public_listing_upstream(http_client, endpoint.upstream_url, merchant.id)
    try:
        check_private_config(
            enabled=endpoint.private_402_enabled,
            pubkey=endpoint.private_pubkey,
            hd_xpub=endpoint.private_hd_xpub,
            network=get_settings().kaspa_network,
            price_currency=endpoint.price_currency,
            pricing_mode=endpoint.pricing_mode,
        )
    except PrivateConfigError:
        await session.rollback()
        raise
    if previous_hd_xpub is not None and _hd_identity_or_none(previous_hd_xpub) is not None:
        # Keep the xpub this endpoint holds (or is leaving) reserved for it, even when the PATCH clears it.
        await session.execute(select(func.pg_advisory_xact_lock(_HD_XPUB_LOCK_KEY)))
        await _record_hd_xpub(session, previous_hd_xpub, endpoint.id)
    if endpoint.private_hd_xpub is not None and endpoint.private_hd_xpub != previous_hd_xpub:
        new_identity = hd_xpub_identity(endpoint.private_hd_xpub)
        old_identity = None if previous_hd_xpub is None else _hd_identity_or_none(previous_hd_xpub)
        if new_identity != old_identity:
            try:
                await _check_hd_xpub_unused(session, endpoint.private_hd_xpub, exclude_id=endpoint.id)
            except PrivateConfigError:
                await session.rollback()
                raise
        await _record_hd_xpub(session, endpoint.private_hd_xpub, endpoint.id)
    # private_hd_next_index is never reset: the endpoint always continues from its high-water index, so an xpub that
    # comes back (cleared and set again, or X to Y to X) never re-derives an address it already handed out.
    # CONTRACT v2.11: a price below the on-chain minimum is only valid while the endpoint is prepaid-only.
    if not endpoint.prepaid_only and endpoint.price_currency is PriceCurrency.KAS and endpoint.price_sompi is not None:
        try:
            check_on_chain_price(endpoint.price_sompi)
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(
                status_code=422,
                detail=f"{exc}; set prepaid_only=true to price this endpoint below the on-chain minimum",
            ) from exc
    try:
        check_channel_price_sompi(
            channel_price_sompi=endpoint.channel_price_sompi,
            price_sompi=endpoint.price_sompi,
            price_currency=endpoint.price_currency,
            pricing_mode=endpoint.pricing_mode,
            prepaid_only=endpoint.prepaid_only,
        )
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    price_fields_touched = bool(set(changed_fields) & _PRICE_UPDATE_FIELDS) or bool(
        set(changed_fields) & _METERED_UPDATE_FIELDS
    )
    involves_usd = PriceCurrency.USD in (previous_price_currency, endpoint.price_currency)
    try:
        if price_fields_touched and involves_usd:
            rate_cache: dict[str, Decimal] = {}
            old_effective_sompi = await effective_price_sompi(
                previous_price_currency,
                previous_price_sompi,
                previous_price_usd_micros,
                oracle,
                rate_cache=rate_cache,
            )
            new_effective_sompi = await effective_price_sompi(
                endpoint.price_currency,
                endpoint.price_sompi,
                endpoint.price_usd_micros,
                oracle,
                rate_cache=rate_cache,
            )
        else:
            old_effective_sompi = previous_price_sompi
            new_effective_sompi = endpoint.price_sompi
    except (PriceOracleUnavailableError, ValueError):
        if not involves_usd:
            raise
        await session.rollback()
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": "oracle_unavailable",
                "code": "oracle_unavailable",
                "message": "price oracle is temporarily unavailable; USD price changes are refused fail closed",
            },
        )
    try:
        price_history_entry = await record_and_guard_price_change(
            session,
            endpoint,
            old_effective_sompi,
            new_effective_sompi,
            get_settings(),
        )
    except PriceChangeCooldownError as exc:
        await session.rollback()
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": "price_change_cooldown",
                "code": "price_change_cooldown",
                "message": exc.message,
                "retry_after_seconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    await session.flush()
    await enqueue_event(
        session,
        merchant_id=merchant.id,
        event_type="endpoint.updated",
        data=endpoint_event_data(endpoint, changed_fields),
        source_id=None,
    )
    await session.commit()
    await session.refresh(endpoint)
    if endpoint.listing_type == "agent":
        await _invalidate_agent_listings(redis)
    elif price_history_entry is not None:
        try:
            await redis.delete(DIRECTORY_CACHE_KEY)
        except RedisError:
            logger.warning("directory cache invalidation failed after price update", exc_info=True)
    return EndpointRead.model_validate(endpoint)


@router.delete("/endpoints/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["endpoints"])
async def delete_endpoint(
    endpoint_id: uuid.UUID,
    merchant: CurrentMerchant,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> Response:
    endpoint = await _owned_endpoint(session, merchant, endpoint_id)
    endpoint.is_active = False
    await session.flush()
    await enqueue_event(
        session,
        merchant_id=merchant.id,
        event_type="endpoint.updated",
        data=endpoint_event_data(endpoint, ["is_active"]),
        source_id=None,
    )
    await session.commit()
    if endpoint.listing_type == "agent":
        await _invalidate_agent_listings(redis)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------- OpenAPI import


@dataclass(frozen=True)
class _ImportPlan:
    operation: ParsedOperation
    candidate: EndpointCreate | None
    skip_reason: str | None
    slug: str | None


async def _read_import_body(request: Request) -> bytes:
    too_large = HTTPException(
        status_code=413,
        detail=f"request body exceeds {OPENAPI_IMPORT_MAX_REQUEST_BYTES} bytes "
        f"(the OpenAPI document itself may be at most {OPENAPI_MAX_DOCUMENT_BYTES} bytes)",
    )
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > OPENAPI_IMPORT_MAX_REQUEST_BYTES:
        raise too_large
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > OPENAPI_IMPORT_MAX_REQUEST_BYTES:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


def _import_request_or_422(raw: bytes) -> OpenApiImportRequest:
    try:
        return OpenApiImportRequest.model_validate_json(raw)
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors(include_url=False)]
        raise RequestValidationError(errors) from exc


def _forbidden_upstream(url: str, merchant: Merchant) -> str | None:
    try:
        check_upstream_target(url, merchant.id)
    except UpstreamTargetForbiddenError as exc:
        return str(exc)
    return None


def _row_error(index: int, message: str) -> dict[str, Any]:
    return {"type": "value_error", "loc": ["body", "selections", index], "msg": message, "input": None}


async def _taken_slugs(session: AsyncSession, bases: set[str]) -> set[str]:
    if not bases:
        return set()
    prefixes = sorted({base[: SLUG_MAX_LENGTH - 8].rstrip("-") for base in bases})
    rows = await session.execute(
        select(Endpoint.slug).where(or_(*[Endpoint.slug.startswith(prefix, autoescape=True) for prefix in prefixes]))
    )
    return set(rows.scalars())


async def _plan_import(
    session: AsyncSession, payload: OpenApiImportRequest, operations: list[ParsedOperation]
) -> list[_ImportPlan]:
    """Validate every operation as a hand-made EndpointCreate would be, then allocate deterministic slugs."""
    staged: list[tuple[ParsedOperation, EndpointCreate | None, str | None]] = []
    for operation in operations:
        if operation.skip_reason is not None:
            staged.append((operation, None, operation.skip_reason))
            continue
        try:
            validated = EndpointCreate(
                name=endpoint_name(operation),
                description=operation.description or operation.summary,
                category=payload.category or operation.tag,
                upstream_url=upstream_url_for(str(payload.upstream_base_url), operation.path),
                price_currency=payload.default_price_currency,
                price_sompi=payload.default_price_sompi,
                price_usd_micros=payload.default_price_usd_micros,
                allowed_methods=[operation.method],
                is_public_listed=payload.is_public_listed,
            )
        except ValidationError as exc:
            staged.append((operation, None, f"cannot be imported: {exc.errors()[0]['msg']}"))
            continue
        staged.append((operation, validated, None))
    _listing_allowed_or_403(payload.is_public_listed)
    bases = {slug_base(operation) for operation, candidate, _ in staged if candidate is not None}
    taken = await _taken_slugs(session, bases)
    plans: list[_ImportPlan] = []
    for operation, candidate, reason in staged:
        slug = None
        if candidate is not None:
            slug = allocate_slug(slug_base(operation), taken)
            taken.add(slug)
        plans.append(_ImportPlan(operation=operation, candidate=candidate, skip_reason=reason, slug=slug))
    return plans


def _preview_row(plan: _ImportPlan, payload: OpenApiImportRequest) -> OpenApiOperationPreview:
    operation = plan.operation
    base_url = get_settings().public_base_url
    proxy_url = f"{base_url}{PROXY_PATH_PREFIX}/{plan.slug}" if plan.slug else None
    return OpenApiOperationPreview(
        key=operation.key,
        method=operation.method,
        path=operation.path,
        operation_id=operation.operation_id,
        summary=operation.summary,
        path_params=list(operation.path_params),
        importable=plan.candidate is not None,
        skip_reason=plan.skip_reason,
        slug=plan.slug,
        upstream_url=str(plan.candidate.upstream_url) if plan.candidate is not None else None,
        proxy_path=f"{PROXY_PATH_PREFIX}/{plan.slug}{proxy_suffix(operation.path)}" if plan.slug else None,
        proxy_url=proxy_url,
        price_currency=payload.default_price_currency,
        price_sompi=payload.default_price_sompi,
        price_usd_micros=payload.default_price_usd_micros,
    )


IMPORT_DOC = """Import paid endpoints from an OpenAPI 3.0/3.1 document (JSON or YAML).

`mode: "preview"` parses the document (`spec_text`, or `spec_url` fetched through the SSRF guard) and lists every
operation with its proposed slug, upstream URL and buyer route; nothing is written. `mode: "create"` re-parses the
same document and creates one endpoint per entry in `selections` (method + path, optional price override)
in ONE transaction: either every selected endpoint is created or none is.

Prices: `default_price_currency` is `KAS` (default) or `USD`. KAS imports send `default_price_sompi` and optional
per-row `price_sompi` (each >= the 0.6 KAS minimum); USD imports send `default_price_usd_micros` and optional
per-row `price_usd_micros` (1 USD = 1_000_000 micros) and create USD-priced endpoints whose `price_sompi` is null.
A price field in the other currency is a 422 at its own location, e.g. `["body", "selections", 2, "price_sompi"]`.

Path parameters map onto the proxy's suffix routing: `GET /pets/{petId}` becomes an endpoint whose upstream URL is
`<base>/pets` and which buyers call as `/p/<slug>/<petId>`. Limits: document <= 2 MiB, <= 500 operations, only local
`#/...` references, nesting depth <= 100, YAML aliases <= 1000.
"""


@router.post(
    "/endpoints/import",
    tags=["endpoints"],
    summary="Preview or create endpoints from an OpenAPI document",
    description=IMPORT_DOC,
    response_model=None,
    responses={
        200: {"model": OpenApiImportPreview, "description": "mode=preview"},
        201: {"model": OpenApiImportCreated, "description": "mode=create"},
        409: {"description": "a slug was taken concurrently; nothing was created"},
        413: {"description": "request body or OpenAPI document too large"},
        422: {"description": "invalid request, unsupported or malformed document, or a per-row selection error"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": OpenApiImportRequest.model_json_schema()}},
        }
    },
)
async def import_openapi(
    request: Request,
    merchant: CurrentMerchant,
    session: DbSession,
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
) -> JSONResponse:
    if merchant.kaspa_address is None:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error": "kaspa_payout_required",
                "detail": "a Kaspa payout address is required to create GateKeeper 402 endpoints",
                "message": "a Kaspa payout address is required to create GateKeeper 402 endpoints",
            },
        )
    payload = _import_request_or_422(await _read_import_body(request))
    encrypted = _headers_or_422(payload.upstream_headers)
    try:
        if payload.spec_text is not None:
            text = payload.spec_text
        else:
            text = await fetch_document(http_client, str(payload.spec_url))
        document = await asyncio.to_thread(load_document, text)
        operations = parse_operations(document)
    except OpenApiImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    plans = await _plan_import(session, payload, operations)

    if payload.mode == "preview":
        title, api_version = document_info(document)
        preview = OpenApiImportPreview(
            openapi_version=str(document["openapi"]),
            title=title,
            api_version=api_version,
            servers=document_servers(document),
            operation_count=len(plans),
            importable_count=sum(1 for plan in plans if plan.candidate is not None),
            default_price_currency=payload.default_price_currency,
            default_price_sompi=payload.default_price_sompi,
            default_price_usd_micros=payload.default_price_usd_micros,
            min_price_sompi=min_price_sompi(),
            operations=[_preview_row(plan, payload) for plan in plans],
        )
        return JSONResponse(content=preview.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    by_key = {(plan.operation.method, plan.operation.path): plan for plan in plans}
    errors: list[dict[str, Any]] = []
    chosen: list[tuple[_ImportPlan, PriceCurrency, int]] = []
    for index, selection in enumerate(payload.selections or []):
        plan = by_key.get((selection.method, selection.path))
        if plan is None:
            errors.append(_row_error(index, f"{selection.method} {selection.path} is not an operation in the document"))
        elif plan.candidate is None or plan.slug is None:
            errors.append(_row_error(index, f"{plan.operation.key} cannot be imported: {plan.skip_reason}"))
        elif (forbidden := _forbidden_upstream(str(plan.candidate.upstream_url), merchant)) is not None:
            errors.append(_row_error(index, f"{plan.operation.key} cannot be imported: {forbidden}"))
        else:
            currency, amount = payload.row_price(selection)
            chosen.append((plan, currency, amount))
    if errors:
        raise RequestValidationError(errors)

    if payload.is_public_listed and chosen:
        await check_listing_eligibility(session, merchant.id, new_listings=len(chosen))
        checked: set[str] = set()
        for plan, _currency, _amount in chosen:
            assert plan.candidate is not None  # noqa: S101 - guaranteed by the selection loop above
            url = str(plan.candidate.upstream_url)
            if url not in checked:
                checked.add(url)
                await check_public_listing_upstream(http_client, url, merchant.id)

    endpoints: list[Endpoint] = []
    for plan, currency, amount in chosen:
        candidate = plan.candidate
        assert candidate is not None and plan.slug is not None  # noqa: S101 - guaranteed by the loop above
        endpoints.append(
            Endpoint(
                merchant_id=merchant.id,
                slug=plan.slug,
                name=candidate.name,
                description=candidate.description,
                category=candidate.category,
                upstream_url=str(candidate.upstream_url),
                upstream_headers_encrypted=encrypted,
                price_currency=currency,
                price_sompi=amount if currency is PriceCurrency.KAS else None,
                price_usd_micros=amount if currency is PriceCurrency.USD else None,
                allowed_methods=list(candidate.allowed_methods),
                is_public_listed=candidate.is_public_listed,
                free_trial_calls=payload.free_trial_calls,
            )
        )
    session.add_all(endpoints)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="a proposed slug was taken while importing; nothing was created - preview again",
        ) from exc
    for endpoint in endpoints:
        await enqueue_event(
            session,
            merchant_id=merchant.id,
            event_type="endpoint.created",
            data=endpoint_event_data(endpoint),
            source_id=str(endpoint.id),
        )
    await session.commit()
    for endpoint in endpoints:
        await session.refresh(endpoint)
    created = OpenApiImportCreated(
        created_count=len(endpoints), created=[EndpointRead.model_validate(endpoint) for endpoint in endpoints]
    )
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=created.model_dump(mode="json"))


# ---------------------------------------------------------------- settlements & analytics


@router.get("/settlements", response_model=list[SettlementRead], tags=["settlements"])
async def list_settlements(
    merchant: CurrentMerchant,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=STATEMENT_OFFSET_MAX)] = 0,
) -> list[SettlementRead]:
    rows = (
        await session.execute(
            select(Settlement)
            .where(Settlement.merchant_id == merchant.id)
            .order_by(desc(Settlement.created_at), desc(Settlement.id))
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return [SettlementRead.model_validate(row) for row in rows]


@router.get("/statement", response_model=OperatorStatement, tags=["analytics"])
async def get_statement(
    merchant: CurrentMerchant,
    session: DbSession,
    start: datetime | None = None,
    end: datetime | None = None,
    slug: Annotated[str | None, Query(pattern=SLUG_RE)] = None,
    kind: Literal["kaspa-node"] | None = None,
    limit: Annotated[int, Query(ge=1, le=STATEMENT_PAGE_MAX)] = STATEMENT_PAGE_DEFAULT,
    offset: Annotated[int, Query(ge=0, le=STATEMENT_OFFSET_MAX)] = 0,
) -> OperatorStatement:
    try:
        query = OperatorStatementQuery(start=start, end=end, slug=slug, kind=kind, limit=limit, offset=offset)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    period_start, period_end = resolve_period(query.start, query.end)
    try:
        return await load_operator_statement(
            session,
            merchant_id=merchant.id,
            period_start=period_start,
            period_end=period_end,
            slug=query.slug,
            kind=query.kind,
            limit=query.limit,
            offset=query.offset,
        )
    except StatementDataError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.get("/analytics", response_model=MerchantAnalytics, tags=["analytics"])
async def analytics(
    merchant: CurrentMerchant,
    session: DbSession,
    start: datetime | None = None,
    end: datetime | None = None,
) -> MerchantAnalytics:
    period_start, period_end = resolve_period(start, end)
    in_period = (
        Settlement.merchant_id == merchant.id,
        Settlement.status == SettlementStatus.SETTLED,
        Settlement.settled_at >= period_start,
        Settlement.settled_at < period_end,
    )
    zero = Decimal(0)
    totals = (
        await session.execute(
            select(
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.amount_sompi), 0),
                func.coalesce(func.sum(Settlement.merchant_amount_sompi), 0),
                func.coalesce(func.sum(Settlement.fee_amount_sompi), 0),
                func.coalesce(func.sum(Settlement.usd_value_at_settlement), zero),
            ).where(*in_period)
        )
    ).one()
    day = cast(func.timezone("UTC", Settlement.settled_at), Date).label("day")
    daily_rows = (
        await session.execute(
            select(
                day,
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.amount_sompi), 0),
                func.coalesce(func.sum(Settlement.merchant_amount_sompi), 0),
                func.coalesce(func.sum(Settlement.fee_amount_sompi), 0),
                func.coalesce(func.sum(Settlement.usd_value_at_settlement), zero),
            )
            .where(*in_period)
            .group_by(day)
            .order_by(day)
        )
    ).all()
    endpoint_rows = (
        await session.execute(
            select(
                Endpoint.id,
                Endpoint.slug,
                Endpoint.name,
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.merchant_amount_sompi), 0),
                func.coalesce(func.sum(Settlement.usd_value_at_settlement), zero),
            )
            .join(Endpoint, Endpoint.id == Settlement.endpoint_id)
            .where(*in_period)
            .group_by(Endpoint.id, Endpoint.slug, Endpoint.name)
            .order_by(desc(func.sum(Settlement.merchant_amount_sompi)), Endpoint.slug)
        )
    ).all()
    return MerchantAnalytics(
        merchant_id=merchant.id,
        network=get_settings().kaspa_network,
        period_start=period_start,
        period_end=period_end,
        total_calls=int(totals[0]),
        gross_sompi=int(totals[1]),
        merchant_sompi=int(totals[2]),
        fee_sompi=int(totals[3]),
        usd_value=Decimal(totals[4]),
        daily=[
            DailyRevenue(
                day=row[0],
                call_count=int(row[1]),
                gross_sompi=int(row[2]),
                merchant_sompi=int(row[3]),
                fee_sompi=int(row[4]),
                usd_value=Decimal(row[5]),
            )
            for row in daily_rows
        ],
        by_endpoint=[
            EndpointRevenue(
                endpoint_id=row[0],
                slug=row[1],
                name=row[2],
                call_count=int(row[3]),
                merchant_sompi=int(row[4]),
                usd_value=Decimal(row[5]),
            )
            for row in endpoint_rows
        ],
    )


def _csv_line(values: list[str]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow(values)
    return buffer.getvalue()


async def _tax_csv_stream(
    maker: async_sessionmaker[AsyncSession],
    merchant_id: uuid.UUID,
    period_start: datetime,
    period_end: datetime,
) -> AsyncIterator[str]:
    yield _csv_line(list(TAX_CSV_COLUMNS))
    statement = (
        select(Settlement, Endpoint.slug)
        .join(Endpoint, Endpoint.id == Settlement.endpoint_id)
        .where(
            Settlement.merchant_id == merchant_id,
            Settlement.status == SettlementStatus.SETTLED,
            Settlement.settled_at >= period_start,
            Settlement.settled_at < period_end,
        )
        .order_by(Settlement.settled_at, Settlement.id)
        .execution_options(yield_per=CSV_CHUNK_ROWS)
    )
    async with maker() as session:
        result = await session.stream(statement)
        pending: list[str] = []
        async for settlement, slug in result:
            settled_at = settlement.settled_at if settlement.settled_at is not None else settlement.created_at
            row = TaxReportRow(
                settled_at_utc=_as_utc(settled_at),
                tx_id=settlement.tx_id,
                network=settlement.network,
                endpoint_slug=slug,
                payer_address=settlement.payer_address,
                gross_kas=sompi_to_kas(settlement.amount_sompi),
                merchant_kas=sompi_to_kas(settlement.merchant_amount_sompi),
                platform_fee_kas=sompi_to_kas(settlement.fee_amount_sompi),
                kas_usd_rate=settlement.kas_usd_rate,
                usd_value_at_settlement=settlement.usd_value_at_settlement,
            )
            pending.append(_csv_line(row.as_csv_row()))
            if len(pending) >= CSV_CHUNK_ROWS:
                yield "".join(pending)
                pending = []
        if pending:
            yield "".join(pending)


@router.get("/tax-report.csv", response_class=StreamingResponse, tags=["analytics"])
async def tax_report(
    merchant: CurrentMerchant,
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    start: datetime | None = None,
    end: datetime | None = None,
) -> StreamingResponse:
    period_start, period_end = resolve_period(start, end)
    filename = f"kasgate-tax-report-{period_start:%Y%m%d}-{period_end:%Y%m%d}.csv"
    return StreamingResponse(
        _tax_csv_stream(maker, merchant.id, period_start, period_end),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------- public: directory & quote


def _reputation(row: SellerReputation | None, fallback: datetime) -> Reputation:
    if row is None:
        return Reputation(
            score=None, success_rate=None, paid_calls_30d=0, distinct_payers_30d=0, tenure_days=0, updated_at=fallback
        )
    return Reputation(
        score=row.score,
        success_rate=row.success_rate,
        paid_calls_30d=row.counted_calls_30d,
        distinct_payers_30d=row.distinct_payers_30d,
        tenure_days=row.tenure_days,
        updated_at=row.updated_at,
    )


def _seller_info(
    display_name: str, merchant_id: uuid.UUID, sellers: dict[uuid.UUID, SellerReputation], moment: datetime
) -> SellerInfo:
    return SellerInfo(display_name=display_name, reputation=_reputation(sellers.get(merchant_id), moment))


def _listing_http_client(request: Request) -> httpx.AsyncClient | None:
    # Read safely so that listing responses never fail because the lookup client is unavailable.
    client = getattr(request.app.state, "http_client", None)
    return client if isinstance(client, httpx.AsyncClient) else None


async def _listing_demo_tx(slugs: list[str], settings: Settings, client: httpx.AsyncClient | None) -> str | None:
    if client is None or settings.kaspa_network != "kaspa:testnet-10":
        return None
    from app.directory_playground import listing_demo_tx, needs_listing_demo_tx

    if not needs_listing_demo_tx(slugs, settings):
        return None
    return await listing_demo_tx(settings, client)


async def _build_directory(
    session: AsyncSession, redis: Redis, client: httpx.AsyncClient | None = None
) -> DirectoryManifest:
    settings = get_settings()
    rows = (
        await session.execute(
            select(Endpoint, Merchant.display_name, Merchant.kaspa_address)
            .join(Merchant, Merchant.id == Endpoint.merchant_id)
            .where(
                Endpoint.is_active.is_(True),
                Endpoint.is_public_listed.is_(True),
                Merchant.is_active.is_(True),
                Merchant.kaspa_address.is_not(None),
            )
            .order_by(Endpoint.created_at, Endpoint.id)
            .limit(DIRECTORY_MAX_ENTRIES)
        )
    ).all()
    sellers, by_slug = await load_reputation(session)
    health = await load_node_health(redis, [row[0].slug for row in rows if "kaspa-node" in row[0].agent_roles])
    moment = datetime.now(UTC)
    endpoint_ids = [row[0].id for row in rows]
    dispute_counts_30d: dict[uuid.UUID, int] = {}
    if endpoint_ids:
        since_30d = moment - timedelta(days=30)
        dispute_rows = (
            await session.execute(
                select(EndpointDispute.endpoint_id, func.count(EndpointDispute.id))
                .where(
                    EndpointDispute.endpoint_id.in_(endpoint_ids),
                    EndpointDispute.created_at >= since_30d,
                )
                .group_by(EndpointDispute.endpoint_id)
            )
        ).all()
        dispute_counts_30d = {ep_id: int(cnt) for ep_id, cnt in dispute_rows}
    demo_tx_id = await _listing_demo_tx(
        [row[0].slug for row in rows if not (_endpoint_example_url(row[0]) or "").strip()], settings, client
    )
    entries: list[DirectoryEntry] = []
    for endpoint, display_name, pay_to in rows:
        if pay_to is None:
            continue
        cb_active = is_endpoint_circuit_broken(endpoint, now=moment)
        entries.append(
            DirectoryEntry(
                **public_agent_fields(endpoint),
                slug=endpoint.slug,
                name=endpoint.name,
                description=endpoint.description,
                category=endpoint.category,
                agent_roles=list(endpoint.agent_roles),
                node_health=node_health_for(endpoint.agent_roles, endpoint.slug, health),
                merchant_display_name=display_name,
                pay_to=pay_to,
                price_currency=endpoint.price_currency,
                price_sompi=endpoint.price_sompi,
                price_kas=None if endpoint.price_sompi is None else sompi_to_kas(endpoint.price_sompi),
                price_usd_micros=endpoint.price_usd_micros,
                price_usd=None if endpoint.price_usd_micros is None else usd_micros_to_usd(endpoint.price_usd_micros),
                allowed_methods=list(endpoint.allowed_methods),
                proxy_url=f"{settings.public_base_url}{PROXY_PATH_PREFIX}/{endpoint.slug}",
                input_schema=_listing_inputs(endpoint, settings, demo_tx_id)[0],
                maxTimeoutSeconds=None if endpoint.prepaid_only else settings.payment_max_age_seconds,
                bazaar=endpoint_bazaar(endpoint, (endpoint.allowed_methods or ["GET"])[0]),
                example_url=_listing_inputs(endpoint, settings, demo_tx_id)[1],
                prepaid_only=endpoint.prepaid_only,
                free_trial_calls=endpoint.free_trial_calls,
                reputation=_reputation(by_slug.get(endpoint.slug), moment),
                seller=_seller_info(display_name, endpoint.merchant_id, sellers, moment),
                channel_price_sompi=listing_channel_price_sompi(endpoint),
                private402=private402_metadata(endpoint),
                pay_to_mode=pay_to_mode_for(endpoint),
                price_updated_at=format_iso_utc(endpoint.price_updated_at),
                previous_price_sompi=endpoint.previous_price_sompi,
                price_spike_warning=bool(endpoint.price_spike_warning),
                circuit_broken=cb_active,
                circuit_broken_until=format_iso_utc(endpoint.circuit_broken_until) if cb_active else None,
                reputation_score=int(endpoint.reputation_score),
                dispute_count_30d=dispute_counts_30d.get(endpoint.id, 0),
            )
        )
    return DirectoryManifest(
        network=settings.kaspa_network,
        # 402 rate: every network serves fee version 2 only (100 bps).
        platform_fee_bps=X402_FEE_BPS_V2,
        gateway_base_url=settings.public_base_url,
        min_output_sompi=settings.min_output_sompi,
        generated_at=moment,
        endpoints=entries,
    )


async def _invalidate_agent_listings(redis: Redis) -> None:
    from app.openapi_discovery import clear_discovery_cache

    clear_discovery_cache()
    try:
        await redis.delete(DIRECTORY_CACHE_KEY, CATALOG_CACHE_KEY)
    except RedisError:
        logger.warning("listing cache invalidation failed after agent update", exc_info=True)


async def _cache_hides_agents(session: AsyncSession, items: list[Any]) -> bool:
    slugs = {
        str(item["slug"])
        for item in items
        if isinstance(item, dict) and item.get("listing_type") == "agent" and "slug" in item
    }
    return bool(await hidden_agent_slugs(session, slugs))


async def _directory_body(session: AsyncSession, redis: Redis, client: httpx.AsyncClient | None = None) -> str | bytes:
    try:
        cached = await redis.get(DIRECTORY_CACHE_KEY)
    except RedisError:
        logger.warning("directory cache read failed", exc_info=True)
        cached = None
    if isinstance(cached, str | bytes) and cached:
        raw = cached.decode("utf-8", errors="ignore") if isinstance(cached, bytes) else cached
        if '"listing_type":"agent"' not in raw:
            return cached
        parsed = json.loads(cached)
        if not await _cache_hides_agents(session, list(parsed.get("endpoints", []))):
            return cached
    body = (await _build_directory(session, redis, client)).model_dump_json()
    try:
        await redis.set(DIRECTORY_CACHE_KEY, body, ex=DIRECTORY_CACHE_TTL_SECONDS)
    except RedisError:
        logger.warning("directory cache write failed", exc_info=True)
    return body


@router.get(
    "/public/latest-settlement",
    response_model=PublicLatestSettlement,
    tags=["public"],
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def public_latest_settlement(
    session: DbSession,
    response: Response,
) -> PublicLatestSettlement:
    """Return the newest verified settled on-chain txid on this network (or active demo merchant address if none)."""
    settings = get_settings()
    response.headers["Cache-Control"] = f"public, max-age={DIRECTORY_CACHE_TTL_SECONDS}"
    row = (
        await session.execute(
            select(Settlement.tx_id, Settlement.settled_at, Settlement.created_at, Settlement.merchant_address)
            .where(
                Settlement.status == SettlementStatus.SETTLED,
                Settlement.network == settings.kaspa_network,
            )
            .order_by(desc(func.coalesce(Settlement.settled_at, Settlement.created_at)))
            .limit(1)
        )
    ).one_or_none()
    if row is not None:
        return PublicLatestSettlement(
            network=settings.kaspa_network,
            tx_id=row.tx_id,
            settled_at=row.settled_at or row.created_at,
            merchant_address=row.merchant_address,
        )
    fallback_addr = (
        await session.execute(
            select(Merchant.kaspa_address)
            .join(Endpoint, Endpoint.merchant_id == Merchant.id)
            .where(Endpoint.slug == "demo-httpbin", Endpoint.is_active.is_(True), Merchant.is_active.is_(True))
            .limit(1)
        )
    ).scalar_one_or_none()
    if fallback_addr is None:
        fallback_addr = (
            await session.execute(
                select(Merchant.kaspa_address)
                .where(Merchant.is_active.is_(True), Merchant.kaspa_address.is_not(None))
                .order_by(Merchant.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
    return PublicLatestSettlement(
        network=settings.kaspa_network,
        tx_id=None,
        settled_at=None,
        merchant_address=fallback_addr,
    )


@router.get("/directory", response_model=DirectoryManifest, tags=["public"])
async def directory(
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    role: AgentRole | None = Query(default=None, description="Only endpoints tagged with this agent role."),
    max_kas: Decimal | None = Query(
        default=None,
        gt=0,
        le=MAX_KAS_FILTER,
        decimal_places=8,
        description="Only KAS-priced endpoints at or below this price.",
    ),
) -> Response:
    headers = {"Cache-Control": f"public, max-age={DIRECTORY_CACHE_TTL_SECONDS}"}
    demo_client = _listing_http_client(request) if get_settings().kaspa_network == "kaspa:testnet-10" else None
    body = await _directory_body(session, redis, demo_client)
    if '"listing_type":"agent"' in (body.decode("utf-8", errors="ignore") if isinstance(body, bytes) else body):
        headers["Cache-Control"] = "no-store"
    if role is None and max_kas is None:
        return Response(content=body, media_type="application/json", headers=headers)
    manifest = DirectoryManifest.model_validate_json(body)
    max_sompi = max_kas_to_sompi(max_kas)
    manifest.endpoints = [
        entry
        for entry in manifest.endpoints
        if (role is None or role in entry.agent_roles)
        and (max_sompi is None or (entry.price_sompi is not None and entry.price_sompi <= max_sompi))
    ]
    return Response(content=manifest.model_dump_json(), media_type="application/json", headers=headers)


@router.get(
    "/quote/{slug}",
    response_model=QuoteResponse,
    responses={404: {"model": X402ErrorBody}, 503: {"model": X402ErrorBody}},
    tags=["public"],
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def quote(
    slug: str,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> Response:
    """A payable quote: the same nonce-bound challenge `/p/{slug}` answers with, valid for `payment_max_age_seconds`."""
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
    if row is None or row[1] is None:
        body = X402ErrorBody(error="endpoint_not_found", message=f"no active endpoint with slug '{slug}'")
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content=body.model_dump(mode="json"))
    endpoint, pay_to = row
    if endpoint.prepaid_only:
        # No on-chain terms exist for a prepaid-only endpoint: answer with the prepaid offer, like /p/{slug}.
        return await prepaid_only_error(
            endpoint, pay_to, oracle, "payment_required", "this endpoint is paid from a prepaid balance only"
        )
    private_hd = None
    if uses_derived_addresses(endpoint):
        # kasgate-private-402-v1: a quote mints a payable nonce, so it allocates a derived address like a 402.
        try:
            private_hd = await allocate_derived_address(endpoint)
        except PrivateAddressError as exc:
            body = X402ErrorBody(error=exc.error, message=exc.message)
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=body.model_dump(mode="json"),
                headers={"Retry-After": "5"},
            )
        pay_to = private_hd.address
    try:
        required = await issue_payment_challenge(redis, endpoint, pay_to, oracle, private_hd=private_hd)
    except OracleUnavailableError as exc:
        logger.warning("USD price unavailable for quote %s: %s", slug, exc)
        body = X402ErrorBody(error="price_unavailable", message="KAS/USD price is temporarily unavailable")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=body.model_dump(mode="json"),
            headers={"Retry-After": "5"},
        )
    except ValueError as exc:
        logger.error("endpoint %s has an unquotable price: %s", slug, exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "endpoint price is not currently payable"},
        )
    except RedisError:
        logger.exception("quote store unavailable")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "quotes are temporarily unavailable"},
            headers={"Retry-After": "5"},
        )
    payload = required.model_dump(mode="json", exclude_none=True)
    payload["channel_price_sompi"] = listing_channel_price_sompi(endpoint)
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- public agent catalog

CATALOG_CACHE_KEY = "kasgate:catalog:v4"
CATALOG_CACHE_TTL_SECONDS = DIRECTORY_CACHE_TTL_SECONDS
CATALOG_MAX_ENTRIES = DIRECTORY_MAX_ENTRIES
CATALOG_DEFAULT_LIMIT = 50
CATALOG_MAX_LIMIT = 200
CATALOG_QUERY_MAX_LENGTH = 120

well_known_router = APIRouter(tags=["public"])


def encode_catalog_cursor(created_at: datetime, endpoint_id: uuid.UUID) -> str:
    stamp = created_at.astimezone(UTC).isoformat()
    raw = f"{stamp}|{endpoint_id}".encode()
    return base64_urlsafe(raw)


def decode_catalog_cursor(value: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64_urlsafe_decode(value).decode("ascii")
        stamp, id_s = raw.split("|", 1)
        created_at = datetime.fromisoformat(stamp)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return created_at.astimezone(UTC), uuid.UUID(id_s)
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=422, detail="invalid cursor") from exc


def base64_urlsafe(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def base64_urlsafe_decode(value: str) -> bytes:
    padded = value + "=" * ((4 - len(value) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def catalog_if_none_match_hits(header: str | None, etag: str) -> bool:
    if header is None or not header.strip():
        return False
    raw = header.strip()
    if raw == "*":
        return True
    token = etag.strip().strip('"')
    for part in raw.split(","):
        item = part.strip()
        if item.startswith("W/"):
            item = item[2:].strip()
        if item.strip('"') == token:
            return True
    return False


def _endpoint_input_schema(endpoint: Endpoint) -> dict[str, object] | None:
    # The endpoints table has no input_schema column; getattr keeps this additive if one is added later.
    value = getattr(endpoint, "input_schema", None)
    return value if isinstance(value, dict) else None


def _endpoint_example_url(endpoint: Endpoint) -> str | None:
    # The endpoints table has no example_url column; getattr keeps this additive if one is added later.
    value = getattr(endpoint, "example_url", None)
    return value if isinstance(value, str) else None


def _listing_inputs(
    endpoint: Endpoint, settings: Settings, demo_tx_id: str | None = None
) -> tuple[dict[str, object], str]:
    """Non null (input_schema, example_url) for one public listing."""
    return (
        listing_input_schema(endpoint.slug, _endpoint_input_schema(endpoint)),
        listing_example_url(endpoint.slug, settings, _endpoint_example_url(endpoint), demo_tx_id=demo_tx_id),
    )


def _catalog_item(
    endpoint: Endpoint,
    *,
    network: str,
    demo_tx_id: str | None = None,
    paid_url: str,
    reputation: Reputation,
    seller: SellerInfo,
    health: dict[str, NodeHealth],
) -> CatalogEndpoint:
    return CatalogEndpoint(
        **public_agent_fields(endpoint),
        slug=endpoint.slug,
        name=endpoint.name,
        description=endpoint.description,
        category=endpoint.category,
        agent_roles=list(endpoint.agent_roles),
        node_health=node_health_for(endpoint.agent_roles, endpoint.slug, health),
        pricing_mode=endpoint.pricing_mode,
        unit=endpoint.unit,
        price_per_unit_kas=(
            None if endpoint.price_per_unit_sompi is None else sompi_to_kas(endpoint.price_per_unit_sompi)
        ),
        max_units_per_call=endpoint.max_units_per_call,
        methods=list(endpoint.allowed_methods),
        price_currency=endpoint.price_currency,
        price_sompi=endpoint.price_sompi,
        price_kas=None if endpoint.price_sompi is None else sompi_to_kas(endpoint.price_sompi),
        price_usd_micros=endpoint.price_usd_micros,
        price_usd=None if endpoint.price_usd_micros is None else usd_micros_to_usd(endpoint.price_usd_micros),
        network=network,
        schemes=(
            ([PREPAID_SCHEME] if endpoint.prepaid_only else [X402_SCHEME, PREPAID_SCHEME])
            + ([TRIAL_SCHEME] if endpoint.free_trial_calls > 0 else [])
        ),
        paid_url=paid_url,
        input_schema=listing_input_schema(endpoint.slug, _endpoint_input_schema(endpoint)),
        maxTimeoutSeconds=None if endpoint.prepaid_only else get_settings().payment_max_age_seconds,
        bazaar=endpoint_bazaar(endpoint, (endpoint.allowed_methods or ["GET"])[0]),
        example_url=listing_example_url(
            endpoint.slug, get_settings(), _endpoint_example_url(endpoint), demo_tx_id=demo_tx_id
        ),
        prepaid_only=endpoint.prepaid_only,
        free_trial_calls=endpoint.free_trial_calls,
        reputation=reputation,
        seller=seller,
        channel_price_sompi=listing_channel_price_sompi(endpoint),
        private402=private402_metadata(endpoint),
        pay_to_mode=pay_to_mode_for(endpoint),
    )


async def _listed_catalog_rows(session: AsyncSession) -> list[tuple[Endpoint, str, str]]:
    """Return (endpoint, cursor, seller name) for every active, publicly listed endpoint of an active merchant.

    Ordered by the seller's settled payment count, then settled volume (sompi), both descending, so proven active
    sellers rank above brand-new listings; ties fall back to the previous order (created_at, id) ascending.
    """
    rows = (
        await session.execute(
            select(Endpoint, Merchant.display_name)
            .join(Merchant, Merchant.id == Endpoint.merchant_id)
            .where(
                Endpoint.is_active.is_(True),
                Endpoint.is_public_listed.is_(True),
                Merchant.is_active.is_(True),
            )
            .order_by(Endpoint.created_at, Endpoint.id)
            .limit(CATALOG_MAX_ENTRIES)
        )
    ).all()
    stats = await settled_payment_stats(session, {endpoint.merchant_id for endpoint, _ in rows})
    ordered = sorted(rows, key=lambda row: tuple(-n for n in stats.get(row[0].merchant_id, (0, 0))))
    return [(endpoint, encode_catalog_cursor(endpoint.created_at, endpoint.id), name) for endpoint, name in ordered]


async def _catalog_snapshot(
    session: AsyncSession, redis: Redis, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    try:
        cached = await redis.get(CATALOG_CACHE_KEY)
    except RedisError:
        logger.warning("catalog cache read failed", exc_info=True)
        cached = None
    if cached:
        try:
            payload = json.loads(cached)
            if isinstance(payload, dict) and "etag" in payload and "entries" in payload:
                raw = cached.decode("utf-8", errors="ignore") if isinstance(cached, bytes) else str(cached)
                if '"listing_type": "agent"' not in raw and '"listing_type":"agent"' not in raw:
                    return payload
                items = [entry.get("item") for entry in payload["entries"]]
                if not await _cache_hides_agents(session, items):
                    return payload
        except ValueError:
            logger.warning("catalog cache contained invalid JSON", exc_info=True)
    settings = get_settings()
    packed = await _listed_catalog_rows(session)
    sellers, by_slug = await load_reputation(session)
    health = await load_node_health(redis, [row[0].slug for row in packed if "kaspa-node" in row[0].agent_roles])
    moment = datetime.now(UTC)
    demo_tx_id = await _listing_demo_tx(
        [row[0].slug for row in packed if not (_endpoint_example_url(row[0]) or "").strip()], settings, client
    )
    entries: list[dict[str, Any]] = []
    public_items: list[dict[str, Any]] = []
    for endpoint, cursor, seller_name in packed:
        item = _catalog_item(
            endpoint,
            network=settings.kaspa_network,
            demo_tx_id=demo_tx_id,
            paid_url=f"{settings.public_base_url}{PROXY_PATH_PREFIX}/{endpoint.slug}",
            reputation=_reputation(by_slug.get(endpoint.slug), moment),
            seller=_seller_info(seller_name, endpoint.merchant_id, sellers, moment),
            health=health,
        )
        public = item.model_dump(mode="json")
        public_items.append(public)
        entries.append({"cursor": cursor, "item": public})
    digest = hashlib.sha256(json.dumps(public_items, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    payload = {
        "etag": f'"{digest}"',
        "network": settings.kaspa_network,
        "gateway_base_url": settings.public_base_url,
        "entries": entries,
    }
    try:
        await redis.set(CATALOG_CACHE_KEY, json.dumps(payload), ex=CATALOG_CACHE_TTL_SECONDS)
    except RedisError:
        logger.warning("catalog cache write failed", exc_info=True)
    return payload


def _catalog_headers(etag: str) -> dict[str, str]:
    return {
        "Cache-Control": f"public, max-age={CATALOG_CACHE_TTL_SECONDS}",
        "ETag": etag,
    }


def _matches_role_and_price(
    item: dict[str, Any], *, role: str | None, max_sompi: int | None, min_score: int | None = None
) -> bool:
    if min_score is not None:
        score = item.get("reputation", {}).get("score")
        if score is None or int(score) < min_score:
            return False
    if role is not None and role not in (item.get("agent_roles") or []):
        return False
    if max_sompi is not None:
        price = item.get("price_sompi")
        return price is not None and int(price) <= max_sompi
    return True


def max_kas_to_sompi(max_kas: Decimal | None) -> int | None:
    return None if max_kas is None else int(max_kas * SOMPI_PER_KAS)


def _paginate_catalog(
    snapshot: dict[str, Any],
    *,
    limit: int,
    cursor: str | None,
    query: str,
    role: str | None = None,
    max_sompi: int | None = None,
    min_score: int | None = None,
) -> CatalogPage:
    entries: list[dict[str, Any]] = list(snapshot["entries"])
    if role is not None or max_sompi is not None or min_score is not None:
        entries = [
            entry
            for entry in entries
            if _matches_role_and_price(entry["item"], role=role, max_sompi=max_sompi, min_score=min_score)
        ]
    if query:
        needle = query.casefold()

        def _hit(entry: dict[str, Any]) -> bool:
            item = entry["item"]
            haystacks = [item.get("slug") or "", item.get("name") or "", item.get("description") or ""]
            return any(needle in str(text).casefold() for text in haystacks)

        entries = [entry for entry in entries if _hit(entry)]
    if cursor is not None:
        # Validate even when the snapshot is empty so a junk cursor never looks like "no more pages".
        decode_catalog_cursor(cursor)
        start = 0
        for index, entry in enumerate(entries):
            if entry["cursor"] == cursor:
                start = index + 1
                break
        else:
            # Cursor is well-formed but not in this snapshot (expired, filtered out, or from another query).
            start = len(entries)
        entries = entries[start:]
    page = entries[:limit]
    next_cursor = page[-1]["cursor"] if len(entries) > limit else None
    items = [CatalogEndpoint.model_validate(entry["item"]) for entry in page]
    return CatalogPage(
        network=snapshot["network"],
        gateway_base_url=snapshot["gateway_base_url"],
        items=items,
        next_cursor=next_cursor,
        limit=limit,
    )


async def build_catalog_response(
    session: AsyncSession,
    redis: Redis,
    request: Request,
    *,
    limit: int,
    cursor: str | None,
    q: str | None,
    role: str | None = None,
    max_kas: Decimal | None = None,
    min_score: int | None = None,
) -> Response:
    query = (q or "").strip()
    if len(query) > CATALOG_QUERY_MAX_LENGTH:
        raise HTTPException(status_code=422, detail=f"q must be at most {CATALOG_QUERY_MAX_LENGTH} characters")
    demo_client = _listing_http_client(request) if get_settings().kaspa_network == "kaspa:testnet-10" else None
    snapshot = await _catalog_snapshot(session, redis, demo_client)
    page = _paginate_catalog(
        snapshot,
        limit=limit,
        cursor=cursor,
        query=query,
        role=role,
        max_sompi=max_kas_to_sompi(max_kas),
        min_score=min_score,
    )
    pubkey, pubkeys = published_keys(get_settings())
    if pubkey is not None:
        page = page.model_copy(update={"receipt_signing_pubkey": pubkey, "receipt_signing_pubkeys": pubkeys})
    body = page.model_dump_json()
    etag = f'"{hashlib.sha256(body.encode()).hexdigest()}"'
    headers = _catalog_headers(etag)
    if '"listing_type":"agent"' in body:
        headers["Cache-Control"] = "no-store"
    if catalog_if_none_match_hits(request.headers.get("if-none-match"), etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/catalog", response_model=CatalogPage, tags=["public"])
async def catalog(
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    limit: int = Query(default=CATALOG_DEFAULT_LIMIT, ge=1, le=CATALOG_MAX_LIMIT),
    cursor: str | None = Query(default=None, min_length=1, max_length=200),
    q: str | None = Query(default=None, max_length=CATALOG_QUERY_MAX_LENGTH),
    role: AgentRole | None = Query(default=None, description="Only endpoints tagged with this agent role."),
    max_kas: Decimal | None = Query(
        default=None,
        gt=0,
        le=MAX_KAS_FILTER,
        decimal_places=8,
        description="Only KAS-priced endpoints at or below this price.",
    ),
    min_score: int | None = Query(
        default=None, ge=0, le=100, description="Only endpoints with a reputation score of at least this (0-100)."
    ),
) -> Response:
    """Public, paginated catalog of merchant-listed endpoints. Cacheable; never includes secrets or upstream URLs."""
    return await build_catalog_response(
        session, redis, request, limit=limit, cursor=cursor, q=q, role=role, max_kas=max_kas, min_score=min_score
    )


@well_known_router.get("/.well-known/kasgate-keys.json", include_in_schema=False)
async def well_known_kasgate_keys() -> Response:
    """Public receipt-signing keys of this gateway: the active BIP-340 key plus retired keys still inside their
    publication window. Both lists are empty (null fields) when no RECEIPT_SIGNING_KEY is configured."""
    settings = get_settings()
    pubkey, pubkeys = published_keys(settings)
    body = {
        "network": settings.kaspa_network,
        "receipt_signing_pubkey": pubkey,
        "receipt_signing_pubkeys": None if pubkeys is None else [k.model_dump(mode="json") for k in pubkeys],
    }
    return JSONResponse(content=body, headers={"Cache-Control": "public, max-age=300"})


def _kasrelay_health_summary(health: NodeHealth | None) -> KasRelayNodeHealthSummary:
    if health is None or health.last_checked_at is None:
        return KasRelayNodeHealthSummary(status="Unknown")
    status_label: KasRelayHealthStatus
    if health.is_synced is True:
        status_label = "Synced"
    elif health.is_synced is False:
        status_label = "Syncing"
    else:
        status_label = "Down"
    return KasRelayNodeHealthSummary(
        status=status_label,
        is_synced=health.is_synced,
        latency_ms=health.latency_ms,
        uptime_24h=health.uptime_24h,
        last_checked_at=health.last_checked_at,
    )


def _kasrelay_payment_modes(entry: DirectoryEntry) -> list[KasRelayPaymentMode]:
    modes: list[KasRelayPaymentMode] = []
    if entry.channel_price_sompi is not None:
        modes.append("channel_voucher")
    modes.append("prepaid")
    if not entry.prepaid_only:
        modes.append("on_chain")
    return modes


@well_known_router.get(
    "/.well-known/kasrelay.json",
    response_model=KasRelayManifest,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def well_known_kasrelay(
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
) -> KasRelayManifest:
    """Machine-readable discovery manifest for active public `kaspa-node` KasRelay routes."""
    directory = await _build_directory(session, redis)
    nodes: list[KasRelayManifestNode] = []
    for entry in directory.endpoints:
        if not is_kasrelay_endpoint(entry.agent_roles) or entry.chargeable is False:
            continue
        effective_sompi = entry.price_sompi or 0
        route = kasrelay_settlement_route(effective_sompi, prepaid_only=entry.prepaid_only)
        nodes.append(
            KasRelayManifestNode(
                slug=entry.slug,
                name=entry.name,
                description=entry.description,
                proxy_url=entry.proxy_url,
                pay_to=entry.pay_to,
                price_currency=entry.price_currency,
                price_sompi=entry.price_sompi,
                price_kas=entry.price_kas,
                price_usd_micros=entry.price_usd_micros,
                price_usd=entry.price_usd,
                channel_price_sompi=entry.channel_price_sompi,
                fee_bps=KASRELAY_FEE_BPS,
                min_fee_sompi=FEE_MIN_SOMPI,
                settlement_route=route,
                payment_modes=_kasrelay_payment_modes(entry),
                allowed_methods=entry.allowed_methods,
                prepaid_only=entry.prepaid_only,
                free_trial_calls=entry.free_trial_calls,
                health=_kasrelay_health_summary(entry.node_health),
                reputation=entry.reputation,
                seller=entry.seller,
                private402=entry.private402,
                price_updated_at=entry.price_updated_at,
                previous_price_sompi=entry.previous_price_sompi,
                price_spike_warning=entry.price_spike_warning,
                circuit_broken=entry.circuit_broken,
                circuit_broken_until=entry.circuit_broken_until,
                reputation_score=entry.reputation_score,
                dispute_count_30d=entry.dispute_count_30d,
            )
        )
    return KasRelayManifest(
        network=directory.network,
        gateway_base_url=directory.gateway_base_url,
        platform_fee_bps=KASRELAY_FEE_BPS,
        min_fee_sompi=FEE_MIN_SOMPI,
        min_vault_close_sompi=MIN_VAULT_CLOSE_SOMPI,
        generated_at=directory.generated_at,
        nodes=nodes,
    )


@well_known_router.get("/.well-known/x402", response_model=CatalogPage)
async def well_known_x402(
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    limit: int = Query(default=CATALOG_DEFAULT_LIMIT, ge=1, le=CATALOG_MAX_LIMIT),
    cursor: str | None = Query(default=None, min_length=1, max_length=200),
    q: str | None = Query(default=None, max_length=CATALOG_QUERY_MAX_LENGTH),
    role: AgentRole | None = Query(default=None, description="Only endpoints tagged with this agent role."),
    max_kas: Decimal | None = Query(
        default=None,
        gt=0,
        le=MAX_KAS_FILTER,
        decimal_places=8,
        description="Only KAS-priced endpoints at or below this price.",
    ),
    min_score: int | None = Query(
        default=None, ge=0, le=100, description="Only endpoints with a reputation score of at least this (0-100)."
    ),
) -> Response:
    """Same catalog as GET /v1/catalog, at the x402 well-known path."""
    return await build_catalog_response(
        session, redis, request, limit=limit, cursor=cursor, q=q, role=role, max_kas=max_kas, min_score=min_score
    )


@router.get("/catalog/{slug}", response_model=CatalogEndpoint, tags=["public"])
async def catalog_item(
    slug: str, request: Request, session: DbSession, redis: Annotated[Redis, Depends(get_redis)]
) -> Response:
    demo_client = _listing_http_client(request) if get_settings().kaspa_network == "kaspa:testnet-10" else None
    snapshot = await _catalog_snapshot(session, redis, demo_client)
    match = next((entry["item"] for entry in snapshot["entries"] if entry["item"]["slug"] == slug), None)
    if match is None:
        body = X402ErrorBody(error="endpoint_not_found", message=f"no listed endpoint with slug '{slug}'")
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content=body.model_dump(mode="json"))
    item_digest = hashlib.sha256(json.dumps(match, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    item_etag = f'"{item_digest}"'
    item_headers = _catalog_headers(item_etag)
    if match.get("listing_type") == "agent":
        item_headers["Cache-Control"] = "no-store"
    if catalog_if_none_match_hits(request.headers.get("if-none-match"), item_etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=item_headers)
    return Response(
        content=CatalogEndpoint.model_validate(match).model_dump_json(),
        media_type="application/json",
        headers=item_headers,
    )


def render_llms_txt(listings: list[tuple[str, str]] | None = None) -> str:
    # 402 fee: every network serves fee version 2 only (1.0 %).
    rate = "1.0%"
    merchant_pct = "99.0"
    settings = get_settings()
    base = settings.public_base_url
    network = settings.kaspa_network
    return (
        "# KasGate\n"
        "\n"
        "KasGate is an x402 v2 pay-per-call gateway on Kaspa. An agent calls a paid URL; without payment the\n"
        "gateway answers HTTP 402 and a PAYMENT-REQUIRED header. The agent builds and signs one Kaspa transaction\n"
        "and retries with PAYMENT-SIGNATURE. A successful call returns the upstream response plus PAYMENT-RESPONSE.\n"
        "\n"
        f"This deployment is on {network}.\n"
        + (
            "It is the Kaspa Testnet-10 deployment (address prefix kaspatest:). Do not send mainnet funds here.\n"
            if network == "kaspa:testnet-10"
            else "It is the Kaspa Mainnet deployment (address prefix kaspa:).\n"
        )
        + "Kaspa Mainnet gateway: https://gw.kasgate.app. Kaspa Testnet-10 gateway: https://gw-testnet.kasgate.app.\n"
        + "\n"
        "## x402 v2 headers\n"
        "\n"
        "All three headers are Base64(JSON) using the standard alphabet, padded.\n"
        "\n"
        '- PAYMENT-REQUIRED: {x402Version: 2, scheme: "kaspa-exact-v1", network, asset: "KAS",\n'
        "  amount (decimal sompi string), payTo, platformFee {feeTo, feeAmount}, nonce, expiresAt}.\n"
        "- PAYMENT-SIGNATURE: {txId, rawTx, payerAddress, nonce, payerProof}. The signed transaction payload\n"
        "  must be kasgate:v1:<nonce>. payerProof is a Schnorr signature over kasgate:v1:<nonce>:<txId>.\n"
        "- PAYMENT-RESPONSE: {txId, settled: true, network, usdValueAtSettlement}.\n"
        "- X-KasGate-Response-Hash: 64 lowercase hex SHA-256 of the exact body bytes the gateway sent\n"
        "  (proxied 2xx /p/{slug} responses only, when the body is fully buffered). Omitted on streams,\n"
        "  non-2xx, 402, and when the gateway has the header disabled.\n"
        "\n"
        "Scheme accepted: kaspa-exact-v1. Paid path prefix: /p/{slug} and /p/{slug}/{path}.\n"
        "\n"
        "## Fee split and price floor\n"
        "\n"
        "Every payment is a single non-custodial Kaspa transaction:\n"
        f"- output 0 is the merchant (payTo): the price minus the platform fee ({merchant_pct}% once the fee is the "
        f"{rate} rate).\n"
        f"- output 1 is the platform treasury (feeTo): max({rate} of the price, 0.2 KAS).\n"
        "- outputs 2+ may only be change back to the buyer.\n"
        "\n"
        "The minimum endpoint price is 0.6 KAS (60,000,000 sompi). At that price the merchant receives 0.4 KAS and\n"
        "the treasury receives the 0.2 KAS floor. Funds never pass through KasGate custody.\n"
        "\n"
        "## Prepaid credit (kasgate-prepaid-v1)\n"
        "\n"
        "Deposit once, then pay calls with signed debits and no transaction per call:\n"
        f"- POST {base}/v1/prepaid/deposits/quote {{slug, payer_address, amount_sompi}} returns a kaspa-exact-v1\n"
        "  challenge for the deposit (at least 0.6 KAS, same split: output 0 merchant, output 1 treasury). Pay it and\n"
        f"  POST {base}/v1/prepaid/deposits with PAYMENT-SIGNATURE. The merchant share becomes credit for that key.\n"
        f"- Per call: POST {base}/v1/prepaid/challenge {{slug, payer_address, method, path, body_hash}},\n"
        "  sign the returned message with the depositing key (Schnorr sign_message) and send X-KasGate-Prepaid:\n"
        "  Base64(JSON{nonce, signature}). The response carries X-KasGate-Prepaid-Receipt; 5xx or no upstream\n"
        "  response is refunded. Rebuild the message from your own request before signing.\n"
        '- Endpoints marked prepaid_only (catalog schemes ["kasgate-prepaid-v1"]) may cost less than 0.6 KAS and\n'
        "  answer 402 with only a kasgate-prepaid-v1 offer in accepts (no PAYMENT-REQUIRED header).\n"
        f"- Balance: GET {base}/v1/prepaid/balance?slug=&payer_address=.\n"
        "\n"
        "## Free trial calls (kasgate-trial-v1)\n"
        "\n"
        "Some endpoints give each buyer key a few free calls. Their 402 carries X-KasGate-Trial-Offer\n"
        "(Base64(JSON{scheme, freeTrialCalls, challengeUrl, statusUrl}), also the JSON field trial)\n"
        "and the catalog lists kasgate-trial-v1.\n"
        f"- POST {base}/v1/trials/challenge {{slug, payer_address, method, path, body_hash}} (P2PK address), sign\n"
        "  the returned message (Purpose kasgate:v1:trial-call, no amount) with that key and send X-KasGate-Trial:\n"
        "  Base64(JSON{nonce, signature}). The response carries X-KasGate-Trial-Remaining and\n"
        "  X-KasGate-Trial-Receipt.\n"
        "- When the trial is used up the gateway answers 402 trial_exhausted with its normal PAYMENT-REQUIRED:\n"
        "  pay it.\n"
        "  Trial calls move no coins and carry no fee; an upstream 5xx or no response gives the trial call back.\n"
        f"- Remaining calls: GET {base}/v1/trials/status?slug=&payer_address=.\n"
        "\n"
        "## Catalog\n"
        "\n"
        "A public machine-readable catalog of endpoints the merchant marked listed (active merchants only):\n"
        f"- {base}/.well-known/x402\n"
        f"- {base}/v1/catalog\n"
        "\n"
        "Query parameters: limit (1-200, default 50), cursor (opaque, from next_cursor), q (optional substring\n"
        "filter on slug, name, or description). Responses include Cache-Control and ETag; send If-None-Match for 304.\n"
        "Each item has slug, name, description, methods, price_currency, price_sompi, price_kas, "
        "price_usd_micros, price_usd, network, schemes, paid_url, and input_schema. "
        "USD prices are not live-converted in the catalog; call GET /v1/quote/{slug} "
        "or the paid URL for the locked sompi amount.\n"
        "(null when the merchant has not published a schema). The catalog never includes API keys, emails, upstream\n"
        "URLs, or other merchant-private fields.\n"
        "\n"
        f"Inspect one listed endpoint: GET {base}/v1/catalog/{{slug}}.\n"
        f"Quote without paying (mints a one-time nonce): GET {base}/v1/quote/{{slug}}.\n"
        "\n"
        "## Buyer SDK and MCP\n"
        "\n"
        "Python SDK (kasgate-client): KasGateClient.discover(gateway_url) and KasGateSyncClient.discover fetch the\n"
        "catalog (read-only, follows pagination). Payments go through KasGateClient / KasGateSyncClient, which honour\n"
        "the max_price_sompi circuit breaker and never sign a challenge above that cap. Catalog entries priced above\n"
        "the cap are still listed and can be filtered with DiscoverResult.payable.\n"
        "\n"
        "MCP server (@kasgate/mcp-server, stdio): list_directory, quote_endpoint, call_paid_endpoint, wallet_status,\n"
        "agent_ledger_summary, vault_open, vault_check and vault_close.\n"
        "Python MCP server (kasgate-mcp, stdio): search_catalog, inspect_endpoint, get_budget, call_with_budget, plus\n"
        "list_directory, quote_endpoint and call_paid_endpoint. call_with_budget reserves the quoted price before\n"
        "signing, enforces a per call maximum and a session spend cap (sompi), releases the reservation on failure,\n"
        "and never logs buyer keys. get_budget reports spent, reserved, and remaining sompi.\n"
        "Prepaid: KasGateClient.prepaid_deposit, prepaid_request and prepaid_balance; Python MCP prepaid_deposit\n"
        "(counts against the session budget), call_prepaid_endpoint and prepaid_balance.\n"
        "Free trials: KasGateClient.request uses an offered trial before paying (use_free_trials=True), and the\n"
        "paying tools try a trial first. See Free trial calls above for the trial challenge and status routes.\n"
        "Merchants get signed webhooks (X-KasGate-Signature: t=<unix>,v1=<hex HMAC-SHA256>); verify them with\n"
        "kasgate_client.verify_webhook_signature.\n"
        "\n"
        "## Paid market-data feeds\n"
        "\n"
        "Listed catalog endpoints on this network (flat 0.6 KAS, one free trial call, call via /p/{slug}):\n"
        "- kaspa-network: current Kaspa DAG block count, DAA score, hashrate (H/s), circulating supply, and\n"
        "  difficulty (cached 15s).\n"
        "- kaspa-address: confirmed balance and UTXO count for one address, passed as the query parameter\n"
        "  address (the address prefix of this network; cached 10s).\n"
        "\n"
        "Protocol details: docs/CONTRACTS.md in the KasGate repository (https://github.com/kasgate/kasgate).\n"
        + _llms_extra_sections(base, listings)
    )


LLMS_LISTINGS_MAX: Final = 200


def _llms_clean(value: str, limit: int = 120) -> str:
    """One line of plain text: control characters and line breaks removed, length capped."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def _llms_extra_sections(base: str, listings: list[tuple[str, str]] | None) -> str:
    lines = ["", "## Live public directory listings", ""]
    if listings is None:
        lines.append(
            f"No listing snapshot is available here. Read the live list at {base}/v1/directory or {base}/v1/catalog."
        )
    elif not listings:
        lines.append("No endpoints are publicly listed on this deployment right now.")
    else:
        lines.append("Active, publicly listed endpoints on this deployment right now (call via /p/{slug}):")
        for slug, name in listings[:LLMS_LISTINGS_MAX]:
            label = _llms_clean(name)
            lines.append(f"- {_llms_clean(slug, 64)}" + (f": {label}" if label else ""))
    lines += [
        "",
        "## 1 click directory playground trials",
        "",
        "Visitors can try a public endpoint that offers free trial calls without paying and without a terminal:",
        f'- POST {base}/v1/directory/{{slug}}/playground-trial with an optional JSON body {{"query": {{...}}}}',
        "  (at most 10 keys). The gateway runs one read only GET against the upstream and returns JSON:",
        '  {slug, upstream_status, latency_ms, content_type, body, truncated, trial_mode: "playground"}.',
        "- Rate limited per client IP (20 calls per 10 minutes) and per client IP and slug (3 calls per 10 minutes);",
        "  429 carries Retry-After. Only active, publicly listed endpoints with free trial calls are eligible.",
        "",
        "## Merchants accepting KasGate",
        "",
        "Public showcase of approved merchants that accept KasGate payments:",
        f"- GET {base}/v1/merchants?category=&channel_type=&q=&limit=50&offset=0",
        "- Empty filters mean no filter. The response lists merchants, the total, and category and channel counts.",
        "",
        "## Real time Kaspa L1 webhooks",
        "",
        "Merchant accounts can subscribe to signed HTTPS callbacks for Kaspa L1 activity on an address",
        "(utxo.incoming, utxo.outgoing, utxo.confirmed):",
        f"- GET and POST {base}/api/l1-webhooks/subscriptions (merchant API key or dashboard session).",
        f"- POST {base}/api/l1-webhooks/subscriptions/prepaid-challenge issues a prepaid debit challenge for the",
        "  subscription fee.",
        f"- PATCH and DELETE {base}/api/l1-webhooks/subscriptions/{{sub_id}}, GET .../{{sub_id}}/deliveries, and",
        "  POST .../{sub_id}/test send a synthetic signed test event.",
        "- Deliveries are signed with the subscription signing secret; verify them before trusting a callback.",
        "",
        "## Safer agent budgets",
        "",
        "Scoped agent budget keys cap what an automated agent may spend:",
        f"- GET and POST {base}/api/agent-budgets/keys, POST {base}/api/agent-budgets/keys/{{key_id}}/revoke",
        "  (merchant API key or dashboard session). The plaintext key is returned only once, at creation.",
        "- The agent sends the key as X-KasGate-Agent-Key on paid calls. Per call, daily and total sompi limits and an",
        "  optional endpoint allowlist are enforced before payment; a call over budget is refused.",
        "",
    ]
    return "\n".join(lines)


async def _llms_live_listings(session: AsyncSession) -> list[tuple[str, str]] | None:
    """(slug, name) of every active, publicly listed endpoint of an active merchant; None when the DB fails."""
    try:
        rows = (
            await session.execute(
                select(Endpoint.slug, Endpoint.name)
                .join(Merchant, Merchant.id == Endpoint.merchant_id)
                .where(
                    Endpoint.is_active.is_(True),
                    Endpoint.is_public_listed.is_(True),
                    Merchant.is_active.is_(True),
                )
                .order_by(Endpoint.slug)
                .limit(LLMS_LISTINGS_MAX)
            )
        ).all()
    except SQLAlchemyError:
        logger.warning("llms.txt listing query failed", exc_info=True)
        return None
    return [(str(slug), str(name or "")) for slug, name in rows]


@well_known_router.get("/llms.txt")
async def llms_txt(session: DbSession) -> PlainTextResponse:
    listings = await _llms_live_listings(session)
    cache_control = f"public, max-age={CATALOG_CACHE_TTL_SECONDS}"
    has_agents = False
    if listings:
        try:
            has_agents = (
                await session.scalar(
                    select(Endpoint.id)
                    .where(
                        Endpoint.slug.in_([slug for slug, _ in listings]),
                        Endpoint.listing_type == "agent",
                    )
                    .limit(1)
                )
            ) is not None
        except SQLAlchemyError:
            await session.rollback()
            has_agents = True
        if has_agents:
            cache_control = "no-store"
    return PlainTextResponse(
        render_llms_txt(listings),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": cache_control},
    )


__all__ = ["router", "well_known_router", "render_llms_txt"]
