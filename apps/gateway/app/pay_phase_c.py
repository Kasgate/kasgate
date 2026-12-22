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
import hashlib
import hmac
import logging
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from redis.asyncio import Redis
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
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
        if not isinstance(v, (int, float, str, Decimal)):
            raise ValueError("min_usd must be a non-negative decimal amount or null")
        raw = v.strip() if isinstance(v, str) else str(v)
        if not raw:
            return None
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError("min_usd must be a valid decimal number") from exc
        if not dec.is_finite():
            raise ValueError("min_usd must be a finite number")
        if dec < Decimal("0"):
            raise ValueError("min_usd must be greater than or equal to 0")
        if dec > _OFFRAMP_MIN_USD_MAX:
            raise ValueError(f"min_usd must be at most {_OFFRAMP_MIN_USD_MAX}")
        exp = dec.as_tuple().exponent
        if isinstance(exp, int) and exp < -2:
            raise ValueError("min_usd may have at most 2 decimal places")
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


async def offramp_signing_secret(db: AsyncSession, merchant_id: uuid.UUID, settings: Settings) -> str:
    """Merchant's active webhook signing secret, or a deterministic HMAC-derived secret when none exists."""
    row = (
        await db.execute(
            select(Webhook.secret_encrypted)
            .where(Webhook.merchant_id == merchant_id, Webhook.is_active.is_(True))
            .order_by(desc(Webhook.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is not None:
        try:
            return decrypt_secret(bytes(row))
        except ValueError:
            logger.warning("could not decrypt webhook secret for merchant %s; falling back to derived key", merchant_id)
    key = settings.encryption_key.encode("utf-8")
    digest = hmac.new(key, f"offramp-signing:{merchant_id}".encode(), hashlib.sha256).hexdigest()
    return f"whsec_{digest}"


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
    secret = await offramp_signing_secret(db, merchant.id, settings)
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


async def _send_offramp_background(
    *,
    url: str,
    secret: str,
    event_id: str,
    envelope: dict[str, Any],
    timeout_seconds: float,
) -> AttemptResult | None:
    client = _OFFRAMP_DISPATCH_CLIENT_OVERRIDE
    owns_client = client is None
    if client is None:
        client = build_webhook_client(timeout_seconds)
    try:
        result = await send_webhook(
            client,
            url=url,
            secret=secret,
            delivery_id=uuid.uuid4(),
            event_id=event_id,
            event_type=OFFRAMP_EVENT_SETTLEMENT_READY,
            body=canonical_body(envelope),
            timeout_seconds=timeout_seconds,
            network=str(envelope["network"]),
        )
        if not result.ok:
            logger.warning(
                "offramp.settlement_ready delivery %s failed (status=%s): %s",
                event_id,
                result.status_code,
                result.error,
            )
        return result
    except Exception:
        logger.warning("offramp.settlement_ready delivery %s raised unexpectedly", event_id, exc_info=True)
        return None
    finally:
        if owns_client:
            await client.aclose()


async def dispatch_offramp_hook_if_eligible(
    db: AsyncSession,
    *,
    merchant_id: uuid.UUID,
    trigger_event: str,
    data: Mapping[str, Any],
    source_id: str,
) -> str | None:
    """Failure-isolated auto-trigger for offramp.settlement_ready on payment.confirmed / settlement.completed.

    Never raises and never rolls back the caller's payment confirmation or settlement transaction.
    Returns the scheduled event_id when dispatched, or None when skipped or on error.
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
            secret = await offramp_signing_secret(db, merchant_id, settings)
            provider = config.provider

        event_id = event_id_for(OFFRAMP_EVENT_SETTLEMENT_READY, f"{trigger_event}:{source_id}")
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
                "settlement_asset": data.get("settlement_asset"),
                "session_id": data.get("session_id"),
                "order_id": data.get("order_id"),
                "txid": data.get("txid") or data.get("kas_tx_id") or data.get("merchant_stablecoin_tx_hash"),
                "source_id": source_id,
            },
        }
        timeout = min(settings.webhook_timeout_seconds, _OFFRAMP_TEST_TIMEOUT_SECONDS)
        task = asyncio.create_task(
            _send_offramp_background(
                url=target_url,
                secret=secret,
                event_id=event_id,
                envelope=envelope,
                timeout_seconds=timeout,
            )
        )
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return event_id
    except Exception:
        logger.warning(
            "offramp.settlement_ready trigger for merchant %s (%s) failed; payment flow unaffected",
            merchant_id,
            trigger_event,
            exc_info=True,
        )
        return None
