"""KasGate Pay v2 Phase C: Non-Custodial Fiat-to-KAS On-Ramp & Merchant Off-Ramp Partner Hooks.

Routes (mounted under /v1/pay):
  - POST /v1/pay/sessions/{session_id}/onramp   (public, IP rate-limited, single-output native KAS only)
  - GET  /v1/pay/offramp                         (owner auth only; kgpos_* blocked with 403)
  - PUT  /v1/pay/offramp                         (owner auth only; strict validation + SSRF guard)
  - POST /v1/pay/offramp/test                    (owner auth only; rate-limited signed offramp.test)

Auto-trigger:
  - dispatch_offramp_hook_if_eligible() is invoked from enqueue_pay_events() when payment.confirmed or
    settlement.completed fires; it is failure-isolated so payment confirmation is never blocked.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from redis.asyncio import Redis
from sqlalchemy import desc, event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.config import get_settings
from app.deps import get_db_session, get_redis
from app.models import OFFRAMP_TRIGGER_EVENTS, Merchant, MerchantOfframpConfig, Webhook
from app.pay_checkout import NO_STORE, PayApiError, PaySession, _load_session, display_state
from app.schemas import WEBHOOK_API_VERSION, validate_webhook_url
from app.security import (
    RateLimit,
    build_webhook_client,
    enforce_rate_limit,
    get_current_merchant,
    limit_by_ip,
)
from app.webhooks import (
    AttemptResult,
    canonical_body,
    decrypt_secret,
    event_id_for,
    get_webhook_client,
    network_fields,
    send_webhook,
)

logger = logging.getLogger("kasgate.pay_phase_c")

router = APIRouter(prefix="/v1/pay", tags=["pay-phase-c"])

_SESSION_ID_RE: Final = re.compile(r"^pay_[0-9a-f]{32}$")
_SOMPI_PER_KAS: Final = 100_000_000
_OFFRAMP_WEBHOOK_MAX_LENGTH: Final = 512
_OFFRAMP_MIN_USD_MAX: Final = Decimal("1000000.00")
_MIN_USD_RE: Final = re.compile(r"^\d{1,7}(\.\d{1,2})?$", re.ASCII)
_OFFRAMP_DEDUPE_TTL_SECONDS: Final = 7 * 24 * 3600
_PENDING_INFO_KEY: Final = "kasgate_offramp_pending"
OFFRAMP_SIGNING_REQUIRED_TEXT: Final = (
    "Configure an active merchant webhook signing secret before enabling or testing off-ramp hooks"
)
_KNOWN_SETTLEMENT_ASSETS: Final = frozenset({"KAS", "USDC", "USDT"})
_OFFRAMP_TEST_TIMEOUT_SECONDS: Final = 10.0

RATE_LIMIT_PAY_ONRAMP: Final = RateLimit("pay_onramp", "rl_unpaid_proxy_per_minute", 60)
RATE_LIMIT_OFFRAMP_TEST: Final = RateLimit("offramp_test", "rl_webhook_test_per_minute", 60)

OFFRAMP_EVENT_TEST: Final = "offramp.test"
OFFRAMP_EVENT_SETTLEMENT_READY: Final = "offramp.settlement_ready"

# Strictly public HTTPS partner deep links; validated at import time against validate_webhook_url.
OFFRAMP_PARTNERS: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "moonpay",
        "name": "MoonPay",
        "supported_assets": ["KAS", "USDC", "USDT"],
        "portal_url": "https://www.moonpay.com/sell",
        "url": "https://www.moonpay.com/sell",
        "description": "Sell settled crypto directly to your bank account or debit card.",
    },
    {
        "id": "transak",
        "name": "Transak",
        "supported_assets": ["USDC", "USDT"],
        "portal_url": "https://global.transak.com/",
        "url": "https://global.transak.com/",
        "description": "Convert settled USDC or USDT to local fiat via bank transfer.",
    },
    {
        "id": "coinbase-commerce",
        "name": "Coinbase",
        "supported_assets": ["USDC", "USDT"],
        "portal_url": "https://www.coinbase.com/",
        "url": "https://www.coinbase.com/",
        "description": "Off-ramp Base USDC to USD with direct bank withdrawals.",
    },
    {
        "id": "custom",
        "name": "Custom Webhook",
        "supported_assets": ["KAS", "USDC", "USDT"],
        "portal_url": "https://kasgate.app/docs/webhooks",
        "url": "https://kasgate.app/docs/webhooks",
        "description": "Send signed settlement-ready events to your own treasury or accounting endpoint.",
    },
)
OFFRAMP_PARTNER_BY_ID: Final[dict[str, dict[str, Any]]] = {p["id"]: p for p in OFFRAMP_PARTNERS}
OFFRAMP_TRIGGER_EVENT_SET: Final[frozenset[str]] = frozenset(OFFRAMP_TRIGGER_EVENTS)

# Track background auto-trigger tasks so they are never garbage-collected mid-flight and can be drained in tests.
_BACKGROUND_TASKS: set[asyncio.Task[AttemptResult | None]] = set()
# Optional override client for deterministic tests of background auto-trigger delivery.
_OFFRAMP_DISPATCH_CLIENT_OVERRIDE: httpx.AsyncClient | None = None


def set_offramp_dispatch_client(client: httpx.AsyncClient | None) -> None:
    """Test hook: override the httpx.AsyncClient used by background offramp.settlement_ready deliveries."""
    global _OFFRAMP_DISPATCH_CLIENT_OVERRIDE
    _OFFRAMP_DISPATCH_CLIENT_OVERRIDE = client


async def drain_offramp_tasks() -> list[AttemptResult | None]:
    """Await all in-flight background offramp.settlement_ready tasks (used in tests and graceful shutdown)."""
    if not _BACKGROUND_TASKS:
        return []
    pending = list(_BACKGROUND_TASKS)
    results = await asyncio.gather(*pending, return_exceptions=False)
    return list(results)


# ---------------------------------------------------------------- Non-custodial Fiat-to-KAS On-Ramp


def _sompi_to_kas_str(sompi: int) -> str:
    """Exact integer-sompi to KAS decimal string with zero floating-point drift."""
    whole, frac = divmod(sompi, _SOMPI_PER_KAS)
    frac_str = f"{frac:08d}".rstrip("0")
    return f"{whole}.{frac_str}" if frac_str else str(whole)


def _is_multi_output_or_non_kas(session: PaySession) -> bool:
    """True unless the session is strictly a single-output native KAS payment directly to the merchant."""
    if session.settlement_asset.upper() != "KAS":
        return True
    if session.stablecoin_settlement is not None:
        return True
    return session.deposit_address != session.settlement_address


def _onramp_disabled(session: PaySession, reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "enabled": False,
            "provider": None,
            "widget_url": None,
            "destination_address": None,
            "amount_kas": None,
            "amount_usd": session.amount_usd,
            "expires_at": session.expires_at,
            "reason": reason,
        },
        headers=NO_STORE,
    )


def _build_onramp_widget_url(base_url: str, *, destination_address: str, amount_kas: str, amount_usd: str) -> str:
    """Validate base_url as strict public HTTPS and attach only direct merchant destination and exact amounts."""
    if "\\" in base_url:
        raise ValueError("widget url must not contain a backslash")
    validated = validate_webhook_url(base_url)
    parts = urlsplit(validated)
    reserved = {"destination_address", "amount_kas", "amount_usd"}
    query_pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in reserved]
    query_pairs.extend(
        [
            ("destination_address", destination_address),
            ("amount_kas", amount_kas),
            ("amount_usd", amount_usd),
        ]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), ""))


@router.post(
    "/sessions/{session_id}/onramp",
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY_ONRAMP))],
)
async def create_session_onramp(
    session_id: str,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    """Public non-custodial fiat-to-KAS on-ramp URL generator for single-output native KAS checkout sessions."""
    if _SESSION_ID_RE.fullmatch(session_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="checkout session not found")
    try:
        session = await _load_session(redis, session_id)
    except PayApiError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.code, "message": exc.message},
            headers=NO_STORE,
        )

    if _is_multi_output_or_non_kas(session):
        return _onramp_disabled(session, "multi_output_not_supported")

    state, _ = display_state(session)
    if state != "ready_to_pay" or session.status != "pending":
        return _onramp_disabled(session, "session_not_payable")

    settings = get_settings()
    provider = settings.kasgate_onramp_provider
    base_url = settings.kasgate_onramp_widget_url
    if not provider or not base_url:
        return _onramp_disabled(session, "onramp_not_configured")

    amount_kas = _sompi_to_kas_str(session.quoted_sompi)
    try:
        widget_url = _build_onramp_widget_url(
            base_url,
            destination_address=session.deposit_address,
            amount_kas=amount_kas,
            amount_usd=session.amount_usd,
        )
    except ValueError:
        logger.warning("KASGATE_ONRAMP_WIDGET_URL failed public HTTPS validation; refusing to emit widget URL")
        return _onramp_disabled(session, "onramp_not_configured")

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "enabled": True,
            "provider": provider,
            "widget_url": widget_url,
            "destination_address": session.deposit_address,
            "amount_kas": amount_kas,
            "amount_usd": session.amount_usd,
            "expires_at": session.expires_at,
        },
        headers=NO_STORE,
    )


# ---------------------------------------------------------------- Merchant Off-Ramp Partner Hooks


def _validate_offramp_url(value: str) -> str:
    if "\\" in value:
        raise ValueError("webhook_url must not contain a backslash")
    if len(value) > _OFFRAMP_WEBHOOK_MAX_LENGTH:
        raise ValueError(f"webhook_url must be at most {_OFFRAMP_WEBHOOK_MAX_LENGTH} characters")
    return validate_webhook_url(value)


class OfframpConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    provider: str | None = None
    partner_id: str | None = None
    webhook_url: str | None = None
    auto_trigger_events: list[str] = Field(default_factory=lambda: ["settlement.completed"])
    min_usd: Decimal | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _strict_enabled(cls, v: object) -> bool:
        if not isinstance(v, bool):
            raise ValueError("enabled must be a boolean")
        return v

    @field_validator("provider", "partner_id", mode="before")
    @classmethod
    def _validate_provider(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("provider must be a string or null")
        cleaned = v.strip().lower()
        if not cleaned:
            return None
        if cleaned not in OFFRAMP_PARTNER_BY_ID:
            allowed = ", ".join(sorted(OFFRAMP_PARTNER_BY_ID))
            raise ValueError(f"unknown off-ramp provider; expected one of: {allowed}")
        return cleaned

    @field_validator("webhook_url", mode="before")
    @classmethod
    def _validate_url(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("webhook_url must be a string or null")
        cleaned = v.strip()
        if not cleaned:
            return None
        return _validate_offramp_url(cleaned)

    @field_validator("auto_trigger_events", mode="before")
    @classmethod
    def _validate_events(cls, v: object) -> list[str]:
        if not isinstance(v, list):
            raise ValueError("auto_trigger_events must be a list of event names")
        seen: list[str] = []
        for item in v:
            if not isinstance(item, str) or item not in OFFRAMP_TRIGGER_EVENT_SET:
                allowed = ", ".join(OFFRAMP_TRIGGER_EVENTS)
                raise ValueError(f"auto_trigger_events may only contain: {allowed}")
            if item in seen:
                raise ValueError("auto_trigger_events must not contain duplicates")
            seen.append(item)
        return seen

    @field_validator("min_usd", mode="before")
    @classmethod
    def _validate_min_usd(cls, v: object) -> Decimal | None:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("min_usd must not be a boolean")
        if isinstance(v, str):
            raw = v
        elif isinstance(v, int):
            raw = str(v)
        elif isinstance(v, float):
            raw = repr(v) if "e" not in repr(v).lower() else format(v, "f")
        elif isinstance(v, Decimal):
            raw = format(v, "f")
        else:
            raise ValueError("min_usd must be a non-negative decimal amount or null")
        if _MIN_USD_RE.fullmatch(raw) is None:
            raise ValueError("min_usd must be a decimal amount between 0 and 1000000 with at most 2 decimals")
        dec = Decimal(raw)
        if dec > _OFFRAMP_MIN_USD_MAX:
            raise ValueError("min_usd must be at most 1000000")
        return dec.quantize(Decimal("0.01"))

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> OfframpConfigUpdate:
        if self.provider is not None and self.partner_id is not None and self.provider != self.partner_id:
            raise ValueError("provider and partner_id must match when both are provided")
        if self.enabled and not self.webhook_url:
            raise ValueError("webhook_url is required when off-ramp hooks are enabled")
        if self.enabled and not self.auto_trigger_events:
            raise ValueError("auto_trigger_events must include at least one event when enabled")
        return self

    @property
    def resolved_provider(self) -> str | None:
        return self.provider if self.provider is not None else self.partner_id


def _format_min_usd(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return f"{value.quantize(Decimal('0.01')):.2f}"


def _serialize_offramp_response(row: MerchantOfframpConfig | None) -> dict[str, Any]:
    enabled = bool(row.enabled) if row is not None else False
    provider = row.provider if row is not None else None
    webhook_url = row.webhook_url if row is not None else None
    events = list(row.auto_trigger_events) if row is not None else ["settlement.completed"]
    min_usd = _format_min_usd(row.min_usd) if row is not None else None
    partner_info = OFFRAMP_PARTNER_BY_ID.get(provider) if provider is not None else None
    partner_portal_url = str(partner_info["portal_url"]) if partner_info is not None else None

    config_block = {
        "enabled": enabled,
        "provider": provider,
        "partner_id": provider,
        "webhook_url": webhook_url,
        "auto_trigger_events": events,
        "min_usd": min_usd,
        "partner_portal_url": partner_portal_url,
    }
    return {
        **config_block,
        "config": config_block,
        "partners": [dict(p) for p in OFFRAMP_PARTNERS],
    }


async def offramp_signing_secret(db: AsyncSession, merchant_id: uuid.UUID) -> str | None:
    """The merchant's active webhook signing secret, or None when there is no usable active merchant webhook.

    Off-ramp deliveries are only ever signed with a secret the merchant already published for its webhooks; no
    key is derived as a fallback."""
    row = (
        await db.execute(
            select(Webhook.secret_encrypted)
            .where(Webhook.merchant_id == merchant_id, Webhook.is_active.is_(True))
            .order_by(desc(Webhook.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    try:
        return decrypt_secret(bytes(row))
    except ValueError:
        logger.warning("could not decrypt the active webhook secret for merchant %s", merchant_id)
        return None


def _webhook_secret_required() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"error": "webhook_secret_required", "message": OFFRAMP_SIGNING_REQUIRED_TEXT},
        headers=NO_STORE,
    )


@router.get("/offramp")
async def get_offramp_config(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> JSONResponse:
    """Owner-only read of the merchant's non-custodial off-ramp partner webhook configuration."""
    row = await db.get(MerchantOfframpConfig, merchant.id)
    return JSONResponse(status_code=status.HTTP_200_OK, content=_serialize_offramp_response(row), headers=NO_STORE)


@router.put("/offramp")
async def update_offramp_config(
    body: OfframpConfigUpdate,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> JSONResponse:
    """Owner-only update of the merchant's non-custodial off-ramp partner webhook configuration."""
    if body.enabled and await offramp_signing_secret(db, merchant.id) is None:
        return _webhook_secret_required()
    row = await db.get(MerchantOfframpConfig, merchant.id)
    now = datetime.now(UTC)
    if row is None:
        row = MerchantOfframpConfig(
            merchant_id=merchant.id,
            enabled=body.enabled,
            provider=body.resolved_provider,
            webhook_url=body.webhook_url,
            auto_trigger_events=list(body.auto_trigger_events),
            min_usd=body.min_usd,
        )
        db.add(row)
    else:
        row.enabled = body.enabled
        row.provider = body.resolved_provider
        row.webhook_url = body.webhook_url
        row.auto_trigger_events = list(body.auto_trigger_events)
        row.min_usd = body.min_usd
        row.updated_at = now
    await db.commit()
    await db.refresh(row)
    return JSONResponse(status_code=status.HTTP_200_OK, content=_serialize_offramp_response(row), headers=NO_STORE)


@router.post("/offramp/test")
async def test_offramp_webhook(
    _request: Request,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_webhook_client)],
) -> JSONResponse:
    """Owner-only rate-limited signed test delivery (offramp.test) to the merchant's saved off-ramp webhook URL."""
    await enforce_rate_limit(redis, RATE_LIMIT_OFFRAMP_TEST, str(merchant.id))
    row = await db.get(MerchantOfframpConfig, merchant.id)
    if row is None or not row.webhook_url:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Save a public https:// webhook_url before sending an off-ramp test event",
        )
    try:
        target_url = _validate_offramp_url(row.webhook_url)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None

    settings = get_settings()
    secret = await offramp_signing_secret(db, merchant.id)
    if secret is None:
        return _webhook_secret_required()
    event_id = event_id_for(OFFRAMP_EVENT_TEST, None)
    envelope: dict[str, Any] = {
        "id": event_id,
        "type": OFFRAMP_EVENT_TEST,
        "api_version": WEBHOOK_API_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "merchant_id": str(merchant.id),
        **network_fields(settings),
        "data": {
            "provider": row.provider,
            "test": True,
            "message": "KasGate off-ramp partner hook test delivery",
        },
    }
    timeout = min(settings.webhook_timeout_seconds, _OFFRAMP_TEST_TIMEOUT_SECONDS)
    result = await send_webhook(
        client,
        url=target_url,
        secret=secret,
        delivery_id=uuid.uuid4(),
        event_id=event_id,
        event_type=OFFRAMP_EVENT_TEST,
        body=canonical_body(envelope),
        timeout_seconds=timeout,
        network=str(envelope["network"]),
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "ok": result.ok,
            "delivered": result.ok,
            "status_code": result.status_code,
            "error": result.error,
            "event_id": event_id,
        },
        headers=NO_STORE,
    )


# ---------------------------------------------------------------- Auto-trigger dispatch


def _extract_amount_usd(data: Mapping[str, Any]) -> Decimal | None:
    for key in ("amount_usd", "net_settlement_usd", "merchant_payout_usd"):
        raw = data.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            dec = Decimal(str(raw))
        except InvalidOperation:
            continue
        if dec.is_finite() and dec >= Decimal("0"):
            return dec
    return None


def _settlement_asset(data: Mapping[str, Any]) -> str | None:
    """The settled asset: `settlement_asset` when present, else derived from the event's `rail` label.

    Rails are `kas:kaspa` (direct KAS) or `<chain>:<asset>` / `<asset>:<chain>` for stablecoin settlements."""
    raw = data.get("settlement_asset")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().upper()
    rail = data.get("rail")
    if isinstance(rail, str):
        for part in rail.split(":"):
            asset = part.strip().upper()
            if asset in _KNOWN_SETTLEMENT_ASSETS:
                return asset
    block = data.get("stablecoin_settlement")
    if isinstance(block, Mapping):
        nested = block.get("rail")
        if isinstance(nested, str):
            for part in nested.split(":"):
                asset = part.strip().upper()
                if asset in _KNOWN_SETTLEMENT_ASSETS:
                    return asset
    return None


def _order_dedupe_id(data: Mapping[str, Any], source_id: str) -> str:
    for key in ("order_id", "session_id"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            return f"{key}:{raw.strip()}"
    return f"source:{source_id}"


@dataclass(frozen=True)
class _PendingOfframp:
    merchant_id: uuid.UUID
    dedupe_id: str
    url: str
    secret: str
    event_id: str
    envelope: dict[str, Any]
    timeout_seconds: float
    transaction: SessionTransaction | None


# In-process dedupe guard (fallback when Redis is unavailable, and a second guard within one process).
_LOCAL_DEDUPE: dict[str, float] = {}


def _local_claim(key: str) -> bool:
    now = asyncio.get_running_loop().time()
    for stale in [k for k, expires in _LOCAL_DEDUPE.items() if expires <= now]:
        del _LOCAL_DEDUPE[stale]
    if key in _LOCAL_DEDUPE:
        return False
    _LOCAL_DEDUPE[key] = now + _OFFRAMP_DEDUPE_TTL_SECONDS
    return True


async def _claim_order_dispatch(merchant_id: uuid.UUID, dedupe_id: str) -> bool:
    """True exactly once per (merchant_id, order): atomic Redis SET NX EX, plus an in-process guard."""
    key = f"{merchant_id}:{dedupe_id}"
    redis_claimed: bool | None = None
    client = _OFFRAMP_DISPATCH_REDIS_OVERRIDE
    owns_client = False
    try:
        if client is None:
            client = Redis.from_url(get_settings().redis_url, decode_responses=True)
            owns_client = True
        redis_claimed = bool(
            await client.set(f"kasgate:offramp:ready:{key}", "1", nx=True, ex=_OFFRAMP_DEDUPE_TTL_SECONDS)
        )
    except Exception:
        logger.warning("off-ramp dedupe store unavailable; using the in-process guard", exc_info=True)
        redis_claimed = None
    finally:
        if owns_client and client is not None:
            try:
                await client.aclose()
            except Exception:
                logger.debug("could not close off-ramp dedupe redis client", exc_info=True)
    if redis_claimed is False:
        return False
    return _local_claim(key)


_OFFRAMP_DISPATCH_REDIS_OVERRIDE: Redis | None = None


def set_offramp_dispatch_redis(client: Redis | None) -> None:
    """Test hook: override the Redis client used for offramp.settlement_ready dedupe."""
    global _OFFRAMP_DISPATCH_REDIS_OVERRIDE
    _OFFRAMP_DISPATCH_REDIS_OVERRIDE = client


async def _send_offramp_background(pending: _PendingOfframp) -> AttemptResult | None:
    client = _OFFRAMP_DISPATCH_CLIENT_OVERRIDE
    owns_client = client is None
    try:
        if not await _claim_order_dispatch(pending.merchant_id, pending.dedupe_id):
            logger.info("offramp.settlement_ready for %s already dispatched; skipping duplicate", pending.dedupe_id)
            return None
        if client is None:
            client = build_webhook_client(pending.timeout_seconds)
        result = await send_webhook(
            client,
            url=pending.url,
            secret=pending.secret,
            delivery_id=uuid.uuid4(),
            event_id=pending.event_id,
            event_type=OFFRAMP_EVENT_SETTLEMENT_READY,
            body=canonical_body(pending.envelope),
            timeout_seconds=pending.timeout_seconds,
            network=str(pending.envelope["network"]),
        )
        if not result.ok:
            logger.warning(
                "offramp.settlement_ready delivery %s failed (status=%s): %s",
                pending.event_id,
                result.status_code,
                result.error,
            )
        return result
    except Exception:
        logger.warning("offramp.settlement_ready delivery %s raised unexpectedly", pending.event_id, exc_info=True)
        return None
    finally:
        if owns_client and client is not None:
            await client.aclose()


def _spawn_pending(items: list[_PendingOfframp]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("no running event loop; %d off-ramp dispatch(es) not scheduled", len(items))
        return
    for item in items:
        task = loop.create_task(_send_offramp_background(item))
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)


def _is_root_transaction(transaction: SessionTransaction) -> bool:
    return transaction.parent is None


@event.listens_for(Session, "after_commit")
def _offramp_after_commit(session: Session) -> None:
    """Schedule queued off-ramp dispatches only once the OUTERMOST transaction has committed.

    Releasing a SAVEPOINT also emits after_commit; that is ignored while a nested transaction is still open."""
    try:
        if session.in_nested_transaction():
            return
        items = session.info.pop(_PENDING_INFO_KEY, None)
        if items:
            _spawn_pending(list(items))
    except Exception:
        logger.warning("could not schedule off-ramp dispatches after commit", exc_info=True)


@event.listens_for(Session, "after_soft_rollback")
def _offramp_after_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    """Drop queued off-ramp dispatches of a rolled-back transaction (outer rollback drops all; a rolled-back
    SAVEPOINT drops only the dispatches queued inside it)."""
    try:
        items: list[_PendingOfframp] | None = session.info.get(_PENDING_INFO_KEY)
        if not items:
            return
        if _is_root_transaction(previous_transaction):
            session.info.pop(_PENDING_INFO_KEY, None)
            return
        kept = [
            item
            for item in items
            if item.transaction is not previous_transaction
            and not _descends_from(item.transaction, previous_transaction)
        ]
        if kept:
            session.info[_PENDING_INFO_KEY] = kept
        else:
            session.info.pop(_PENDING_INFO_KEY, None)
    except Exception:
        session.info.pop(_PENDING_INFO_KEY, None)
        logger.warning("could not clear off-ramp dispatches after rollback", exc_info=True)


def _descends_from(transaction: SessionTransaction | None, ancestor: SessionTransaction) -> bool:
    current = transaction
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def _queue_pending(db: AsyncSession, item_factory: Any) -> None:
    session = db.sync_session
    items: list[_PendingOfframp] = session.info.setdefault(_PENDING_INFO_KEY, [])
    item: _PendingOfframp = item_factory(session.get_nested_transaction())
    if any(existing.merchant_id == item.merchant_id and existing.dedupe_id == item.dedupe_id for existing in items):
        return
    items.append(item)


async def dispatch_offramp_hook_if_eligible(
    db: AsyncSession,
    *,
    merchant_id: uuid.UUID,
    trigger_event: str,
    data: Mapping[str, Any],
    source_id: str,
) -> str | None:
    """Failure-isolated auto-trigger for offramp.settlement_ready on payment.confirmed / settlement.completed.

    The dispatch is only QUEUED on the session here; it is scheduled after the outermost transaction commits and
    dropped if that transaction (or its SAVEPOINT) rolls back. Never raises and never rolls back the caller's
    payment confirmation or settlement transaction. Returns the queued event_id, or None when skipped or on error.
    """
    if trigger_event not in OFFRAMP_TRIGGER_EVENT_SET:
        return None
    try:
        settings = get_settings()
        async with db.begin_nested():
            config = await db.get(MerchantOfframpConfig, merchant_id)
            if config is None or not config.enabled or not config.webhook_url:
                return None
            if trigger_event not in (config.auto_trigger_events or ()):
                return None
            amount_usd = _extract_amount_usd(data)
            threshold = config.min_usd if config.min_usd is not None else Decimal("0")
            if amount_usd is None or amount_usd < threshold:
                return None
            target_url = _validate_offramp_url(config.webhook_url)
            secret = await offramp_signing_secret(db, merchant_id)
            if secret is None:
                logger.warning(
                    "merchant %s has off-ramp hooks enabled but no active webhook signing secret; skipping",
                    merchant_id,
                )
                return None
            provider = config.provider

        dedupe_id = _order_dedupe_id(data, source_id)
        event_id = event_id_for(OFFRAMP_EVENT_SETTLEMENT_READY, f"{merchant_id}:{dedupe_id}")
        order_id = data.get("order_id")
        envelope: dict[str, Any] = {
            "id": event_id,
            "type": OFFRAMP_EVENT_SETTLEMENT_READY,
            "api_version": WEBHOOK_API_VERSION,
            "created_at": datetime.now(UTC).isoformat(),
            "merchant_id": str(merchant_id),
            **network_fields(settings),
            "data": {
                "trigger_event": trigger_event,
                "provider": provider,
                "amount_usd": f"{amount_usd.quantize(Decimal('0.01')):.2f}",
                "settlement_asset": _settlement_asset(data),
                "session_id": data.get("session_id"),
                "order_id": order_id,
                "txid": data.get("txid") or data.get("kas_tx_id") or data.get("merchant_stablecoin_tx_hash"),
                "source_id": source_id,
            },
        }
        timeout = min(settings.webhook_timeout_seconds, _OFFRAMP_TEST_TIMEOUT_SECONDS)

        def build(transaction: SessionTransaction | None) -> _PendingOfframp:
            return _PendingOfframp(
                merchant_id=merchant_id,
                dedupe_id=dedupe_id,
                url=target_url,
                secret=secret,
                event_id=event_id,
                envelope=envelope,
                timeout_seconds=timeout,
                transaction=transaction,
            )

        _queue_pending(db, build)
        return event_id
    except Exception:
        logger.warning(
            "offramp.settlement_ready trigger for merchant %s (%s) failed; payment flow unaffected",
            merchant_id,
            trigger_event,
            exc_info=True,
        )
        return None
