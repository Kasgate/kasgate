"""Anti-spam guardrails for permissionless public self-listing (/v1/catalog, /v1/directory).

A seller may list an endpoint publicly only when:
1. the seller has at least `PUBLIC_LISTING_MIN_SETTLED_PAYMENTS` settled payments,
2. the upstream URL is a public HTTP(S) host (SSRF guard, resolved at request time) and answers a bounded live probe,
3. the seller has fewer than `PUBLIC_LISTING_MAX_PER_SELLER` active public listings.

Admin-flagged platform merchants (UPSTREAM_ADMIN_MERCHANT_IDS) are exempt from 1 and 3, never from the SSRF guard.
"""

import asyncio
import ipaddress
import logging
import uuid
from typing import Final
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Endpoint, Settlement, SettlementStatus
from app.schemas import _BLOCKED_UPSTREAM_SUFFIXES, is_forbidden_ip
from app.security import (
    UpstreamBlockedError,
    UpstreamTargetForbiddenError,
    check_upstream_target,
    is_clean_self_feed_url,
    resolve_public_address,
)

logger = logging.getLogger(__name__)

ERR_SETTLED_PAYMENT_REQUIRED: Final = "public_listing_settled_payment_required"
ERR_LIMIT_REACHED: Final = "public_listing_limit_reached"
ERR_UPSTREAM_NOT_PUBLIC: Final = "public_listing_upstream_not_public"
ERR_UPSTREAM_UNREACHABLE: Final = "public_listing_upstream_unreachable"

# Advisory-lock namespace for serialising one seller's concurrent publishes against the per-seller cap.
_LISTING_LOCK_NAMESPACE: Final = 0x4B47_4C53
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


def _error(status_code: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error_code": error_code, "message": message})


def _is_admin(merchant_id: uuid.UUID) -> bool:
    return merchant_id in set(get_settings().upstream_admin_merchant_ids)


async def settled_payment_stats(
    session: AsyncSession, merchant_ids: set[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """{merchant_id: (settled payment count, settled volume in sompi)} for the given sellers."""
    if not merchant_ids:
        return {}
    rows = (
        await session.execute(
            select(
                Settlement.merchant_id,
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.amount_sompi), 0),
            )
            .where(Settlement.merchant_id.in_(merchant_ids), Settlement.status == SettlementStatus.SETTLED)
            .group_by(Settlement.merchant_id)
        )
    ).all()
    return {merchant_id: (int(count), int(volume)) for merchant_id, count, volume in rows}


async def _lock_seller_listings(session: AsyncSession, merchant_id: uuid.UUID) -> None:
    key = int.from_bytes(merchant_id.bytes[:4], "big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(_LISTING_LOCK_NAMESPACE, key)))


async def check_listing_eligibility(
    session: AsyncSession,
    merchant_id: uuid.UUID,
    *,
    new_listings: int,
    exclude_endpoint_id: uuid.UUID | None = None,
) -> None:
    """Settled-payment gate and per-seller cap for `new_listings` endpoints that become active public listings.

    ``exclude_endpoint_id`` leaves the endpoint being updated out of the count (the session may already hold its
    pending change to public).
    """
    settings = get_settings()
    if new_listings <= 0 or _is_admin(merchant_id):
        return
    minimum = settings.public_listing_min_settled_payments
    if minimum > 0:
        settled = (await settled_payment_stats(session, {merchant_id})).get(merchant_id, (0, 0))[0]
        if settled < minimum:
            raise _error(
                403,
                ERR_SETTLED_PAYMENT_REQUIRED,
                f"public listing requires at least {minimum} settled payment(s) by this seller (currently {settled})",
            )
    cap = settings.public_listing_max_per_seller
    if cap > 0:
        await _lock_seller_listings(session, merchant_id)
        active = int(
            (
                await session.execute(
                    select(func.count(Endpoint.id)).where(
                        Endpoint.merchant_id == merchant_id,
                        Endpoint.is_public_listed.is_(True),
                        Endpoint.is_active.is_(True),
                        *([Endpoint.id != exclude_endpoint_id] if exclude_endpoint_id is not None else []),
                    )
                )
            ).scalar_one()
        )
        if active + new_listings > cap:
            raise _error(
                403,
                ERR_LIMIT_REACHED,
                f"a seller may have at most {cap} active public listing(s) (currently {active})",
            )


def _static_public_host_or_422(url: str) -> tuple[str, int]:
    """Scheme must be http(s); host must not be a local name or a non-public IP literal. Returns (host, port)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url is not a valid URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url may not contain credentials")
    host = (parts.hostname or "").strip("[]").rstrip(".").lower()
    if not host:
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url must include a host")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(_BLOCKED_UPSTREAM_SUFFIXES):
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url may not target a local host")
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        if "." not in host:
            raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url must use a fully qualified domain name") from None
    else:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if is_forbidden_ip(ip):
            raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url may not target a private or reserved IP")
    return host, port if port is not None else _DEFAULT_PORTS[scheme]


async def _public_target_or_422(url: str, merchant_id: uuid.UUID) -> None:
    """Static checks + gateway-origin checks + request-time DNS resolution (every address must be public)."""
    host, port = _static_public_host_or_422(url)
    try:
        check_upstream_target(url, merchant_id)
    except UpstreamTargetForbiddenError as exc:
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, str(exc)) from exc
    try:
        await resolve_public_address(host, port)
    except UpstreamBlockedError as exc:
        raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, "upstream_url must resolve to a public address") from exc


def _redirect_target(url: str, response: httpx.Response) -> str | None:
    if not 300 <= response.status_code < 400:
        return None
    location = response.headers.get("location")
    if not location:
        return None
    return urljoin(url, str(location))


async def check_public_listing_upstream(client: httpx.AsyncClient, url: str, merchant_id: uuid.UUID) -> None:
    """Refuse a public listing whose upstream is not a public host or does not answer a bounded live probe.

    The probe is a streamed GET through the SSRF-guarded upstream client with redirects NOT followed; a redirect
    target is itself validated as a public host (never fetched). Any HTTP answer below 500 (2xx, 3xx, 401, 402,
    403, 405, ...) proves the upstream is live; 5xx, timeouts, DNS / connection failures and SSRF blocks fail closed.
    """
    settings = get_settings()
    _static_public_host_or_422(url)
    if not settings.public_listing_health_check_enabled:
        # Live checks off: the static public-host rules still apply (no DNS lookup, no probe).
        try:
            check_upstream_target(url, merchant_id)
        except UpstreamTargetForbiddenError as exc:
            raise _error(422, ERR_UPSTREAM_NOT_PUBLIC, str(exc)) from exc
        return
    await _public_target_or_422(url, merchant_id)
    if is_clean_self_feed_url(url, settings):
        return
    timeout = settings.public_listing_health_check_timeout_seconds
    try:
        async with asyncio.timeout(timeout):
            request = client.build_request("GET", url, timeout=httpx.Timeout(timeout))
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                status_code = response.status_code
                redirect = _redirect_target(url, response)
            finally:
                await response.aclose()
    except (TimeoutError, httpx.HTTPError, OSError) as exc:
        logger.info("public listing health check failed for merchant %s: %s", merchant_id, type(exc).__name__)
        raise _error(422, ERR_UPSTREAM_UNREACHABLE, "upstream_url did not answer the reachability check") from exc
    if status_code >= 500:
        raise _error(422, ERR_UPSTREAM_UNREACHABLE, f"upstream_url answered the reachability check with {status_code}")
    if redirect is not None:
        # Never follow it; only make sure it does not point at a non-public target.
        await _public_target_or_422(redirect, merchant_id)
