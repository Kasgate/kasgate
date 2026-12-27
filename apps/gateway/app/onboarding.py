"""Guided store setup (GateKeeper onboarding) Phase 1A: sessions, recon, ownership proof, approved writes,
Testnet verification, Mainnet promotion, rollback and human handoff.

Security invariants:
* Every mutating route answers 404 while `GATEKEEPER_ONBOARDING_ENABLED` is false.
* Sessions are strictly merchant scoped: another merchant's session is a 404.
* Store fetches use the guarded, HTTPS only, DNS pinned transport and a deterministic allowlist parser.
* Transient store credentials are AES-256-GCM encrypted (HKDF-SHA256 key, AAD bound to session and merchant),
  expire after 60 minutes, and are wiped on completed, rolled_back, partial_rollback, halted_human_handoff, expired.
* Every store or Mainnet write needs a fresh single use approval token (10 minutes) bound to
  (session, merchant, step, sha256(canonical payload)).
* Two consecutive step failures halt the session for human handoff, atomically under SELECT ... FOR UPDATE.
* The action log is append only.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final
from urllib.parse import parse_qsl, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import Settings, get_settings
from app.deps import get_db_session, get_http_client, get_redis
from app.models import (
    Merchant,
    OnboardingActionLog,
    OnboardingSession,
    OnboardingSnapshot,
    PayLink,
    PayOrder,
    Settlement,
    SettlementStatus,
    Webhook,
)
from app.onboarding_fetch import (
    StoreFetchError,
    StoreUrlError,
    extract_verification_tokens,
    fetch_store_html,
    fetch_store_json,
    parse_json_object,
    parse_recon,
    post_store_json,
    validate_public_https_url,
)
from app.pay_addresses import SettlementAddressError, validate_settlement_address
from app.security import RateLimit, enforce_rate_limit, get_current_merchant
from app.walletless_auth import _deliver_email
from app.webhooks import encrypt_secret

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/onboarding", tags=["onboarding"], include_in_schema=False)

DbSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]
RedisDep = Annotated[Redis, Depends(get_redis)]
HttpClient = Annotated[httpx.AsyncClient, Depends(get_http_client)]

NO_STORE: Final[dict[str, str]] = {"Cache-Control": "no-store"}
PLATFORMS: Final = ("woocommerce", "shopify")
SHOPIFY_MODES: Final = ("pay_link", "partner_bridge")
TERMINAL_STATES: Final = frozenset({"completed", "rolled_back", "partial_rollback", "halted_human_handoff", "expired"})
CREDS_TTL: Final = timedelta(minutes=60)
APPROVAL_TTL: Final = timedelta(minutes=10)
MAX_CONSECUTIVE_FAILURES: Final = 2
STORE_URL_MAX: Final = 500
TX_ID_RE: Final = r"^[0-9a-f]{64}$"
SSE_MAX_SECONDS: Final = 25.0
SSE_POLL_SECONDS: Final = 1.0

RATE_LIMIT_WRITE = RateLimit("onboarding_write", "rl_onboarding_write_per_merchant_per_minute", 60)
RATE_LIMIT_RECON = RateLimit("onboarding_recon", "rl_onboarding_recon_per_merchant_per_minute", 60)

WOO_SETTINGS_OPTION = "woocommerce_kasgate_pay_settings"
WOO_ALLOWED_KEYS: Final = frozenset(
    {"enabled", "network", "gateway_url", "checkout_url", "merchant_api_key", "webhook_secret", "settlement_asset"}
)
WOO_SECRET_KEYS: Final = frozenset({"merchant_api_key", "webhook_secret"})
SHOP_DOMAIN_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")
SHOPIFY_SCOPES: Final[dict[str, frozenset[str]]] = {
    "pay_link": frozenset({"read_shop", "read_products"}),
    "partner_bridge": frozenset({"read_shop", "write_payment_sessions"}),
}
PLUGIN_INSTALL_GUIDANCE: Final = (
    "Install KasGate Pay for WooCommerce from the plugin download, activate it, then open WooCommerce, Settings, "
    "Payments, KasGate Pay and click Generate 15 minute Pairing Code. Run recon again after the plugin is active."
)


# ---------------------------------------------------------------- small helpers


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware is not None else None


def _err(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "detail": message, "message": message, **extra},
        headers=NO_STORE,
    )


def _ok(content: Any, status_code: int = status.HTTP_200_OK) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content, headers=NO_STORE)


def _network_label(settings: Settings) -> str:
    return "mainnet" if settings.kaspa_network == "kaspa:mainnet" else "testnet"


def _not_found() -> JSONResponse:
    return _err(status.HTTP_404_NOT_FOUND, "not_found", "onboarding session not found")


def _disabled() -> JSONResponse:
    return _err(status.HTTP_404_NOT_FOUND, "not_found", "guided store setup is not enabled")


async def _read_json(request: Request) -> dict[str, Any] | JSONResponse:
    raw = await request.body()
    if not raw:
        return {}
    if len(raw) > 16 * 1024:
        return _err(status.HTTP_413_CONTENT_TOO_LARGE, "body_too_large", "request body is too large")
    try:
        data = json.loads(raw)
    except ValueError:
        return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_json", "request body must be valid JSON")
    if not isinstance(data, dict):
        return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_json", "request body must be a JSON object")
    return data


def canonical_payload(body: dict[str, Any]) -> bytes:
    payload = {k: v for k, v in body.items() if k != "approval_token"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def payload_sha256(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_payload(body)).hexdigest()


# ---------------------------------------------------------------- credential encryption


def _creds_key() -> bytes:
    material = base64.urlsafe_b64decode(get_settings().encryption_key.encode("ascii"))
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"kasgate-onboarding-creds-v1").derive(material)


def _aad(session: OnboardingSession) -> bytes:
    return f"{session.id}:{session.merchant_id}".encode("ascii")


def encrypt_creds(session: OnboardingSession, creds: dict[str, Any]) -> bytes:
    nonce = secrets.token_bytes(12)
    plain = json.dumps(creds, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return nonce + AESGCM(_creds_key()).encrypt(nonce, plain, _aad(session))


def decrypt_creds(session: OnboardingSession) -> dict[str, Any] | None:
    blob = session.encrypted_creds_blob
    if not blob or len(blob) < 13:
        return None
    try:
        plain = AESGCM(_creds_key()).decrypt(bytes(blob[:12]), bytes(blob[12:]), _aad(session))
        data = json.loads(plain)
    except Exception:  # noqa: BLE001 - any failure means the credentials are unusable
        return None
    return data if isinstance(data, dict) else None


def wipe_creds(session: OnboardingSession) -> None:
    session.encrypted_creds_blob = None
    session.creds_expires_at = None


# ---------------------------------------------------------------- persistence helpers


async def _load_locked(db: AsyncSession, session_id: uuid.UUID, merchant_id: uuid.UUID) -> OnboardingSession | None:
    stmt = (
        select(OnboardingSession)
        .where(OnboardingSession.id == session_id, OnboardingSession.merchant_id == merchant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _load(db: AsyncSession, session_id: uuid.UUID, merchant_id: uuid.UUID) -> OnboardingSession | None:
    stmt = select(OnboardingSession).where(
        OnboardingSession.id == session_id, OnboardingSession.merchant_id == merchant_id
    )
    return (await db.execute(stmt)).scalar_one_or_none()


def _parse_id(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


async def log_action(
    db: AsyncSession,
    session: OnboardingSession,
    *,
    actor: str,
    action_type: str,
    status_: str,
    summary: str,
    target: str | None = None,
    error_code: str | None = None,
) -> None:
    """Append one action log row (INSERT only)."""
    current = await db.scalar(
        select(func.max(OnboardingActionLog.seq)).where(OnboardingActionLog.session_id == session.id)
    )
    db.add(
        OnboardingActionLog(
            id=uuid.uuid4(),
            session_id=session.id,
            seq=int(current or 0) + 1,
            actor=actor,
            action_type=action_type[:64],
            target=(target or session.store_url)[:256],
            status=status_,
            error_code=error_code[:64] if error_code else None,
            summary=summary[:500],
            created_at=_now(),
        )
    )
    await db.flush()


async def add_snapshot(
    db: AsyncSession,
    session: OnboardingSession,
    *,
    resource_type: str,
    resource_id: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> OnboardingSnapshot:
    current = await db.scalar(
        select(func.max(OnboardingSnapshot.seq)).where(OnboardingSnapshot.session_id == session.id)
    )
    snap = OnboardingSnapshot(
        id=uuid.uuid4(),
        session_id=session.id,
        seq=int(current or 0) + 1,
        resource_type=resource_type,
        resource_id=resource_id[:256],
        before_json=before,
        after_json=after,
        created_at=_now(),
    )
    db.add(snap)
    await db.flush()
    return snap


async def _action_log(db: AsyncSession, session_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(OnboardingActionLog)
            .where(OnboardingActionLog.session_id == session_id)
            .order_by(OnboardingActionLog.seq)
        )
    ).all()
    return [
        {
            "seq": r.seq,
            "actor": r.actor,
            "action_type": r.action_type,
            "target": r.target,
            "status": r.status,
            "error_code": r.error_code,
            "summary": r.summary,
            "created_at": _iso(r.created_at),
            "ts": _iso(r.created_at),
        }
        for r in rows
    ]


async def _snapshots(db: AsyncSession, session_id: uuid.UUID) -> list[OnboardingSnapshot]:
    return list(
        (
            await db.scalars(
                select(OnboardingSnapshot)
                .where(OnboardingSnapshot.session_id == session_id)
                .order_by(OnboardingSnapshot.seq)
            )
        ).all()
    )


def session_json(session: OnboardingSession) -> dict[str, Any]:
    return {
        "id": str(session.id),
        "merchant_id": str(session.merchant_id),
        "platform": session.platform,
        "shopify_mode": session.shopify_mode,
        "environment": session.environment,
        "store_url": session.store_url,
        "state": session.state,
        "current_step": session.current_step,
        "consecutive_failures": session.consecutive_failures,
        "ownership_verified": session.ownership_verified,
        "testnet_tx_id": session.testnet_tx_id,
        "credentials_stored": session.encrypted_creds_blob is not None,
        "creds_expires_at": _iso(session.creds_expires_at),
        "handoff_reference_id": session.handoff_reference_id,
        "created_at": _iso(session.created_at),
        "updated_at": _iso(session.updated_at),
    }


async def session_detail(db: AsyncSession, session: OnboardingSession) -> dict[str, Any]:
    data = session_json(session)
    data["action_log"] = await _action_log(db, session.id)
    data["snapshots"] = [
        {
            "seq": s.seq,
            "resource_type": s.resource_type,
            "resource_id": s.resource_id,
            "before": s.before_json,
            "after": s.after_json,
            "rolled_back_at": _iso(s.rolled_back_at),
        }
        for s in await _snapshots(db, session.id)
    ]
    if session.platform == "shopify":
        data["site_verification"] = site_verification_token(session)
    snaps = await _snapshots(db, session.id)
    data["rollback_available"] = any(x.rolled_back_at is None for x in snaps)
    data["pending_approval"] = public_pending_approval(session)
    return data


def public_pending_approval(session: OnboardingSession) -> dict[str, Any] | None:
    pending = session.pending_approval_json
    if not isinstance(pending, dict) or session.state in TERMINAL_STATES:
        return None
    try:
        expires = datetime.fromisoformat(str(pending.get("expires_at")))
    except ValueError:
        return None
    if (_aware(expires) or _now()) <= _now():
        return None
    keys = (
        "step_key",
        "target_action",
        "approval_token",
        "payload_sha256",
        "payload_hash",
        "expires_at",
        "diff_before",
        "diff_after",
        "action_preview",
        "request_body",
    )
    return {k: pending.get(k) for k in keys}


# ---------------------------------------------------------------- handoff bundle


async def build_handoff_bundle(db: AsyncSession, session: OnboardingSession, reason: str) -> dict[str, Any]:
    log = await _action_log(db, session.id)
    snaps = await _snapshots(db, session.id)
    return {
        "session_id": str(session.id),
        "platform": session.platform,
        "shopify_mode": session.shopify_mode,
        "environment": session.environment,
        "store_host": urlsplit(session.store_url).hostname,
        "state": session.state,
        "current_step": session.current_step,
        "consecutive_failures": session.consecutive_failures,
        "ownership_verified": session.ownership_verified,
        "reason": reason,
        "recent_actions": [
            {k: entry[k] for k in ("seq", "action_type", "status", "error_code", "summary")} for entry in log[-20:]
        ],
        "snapshots": [
            {"seq": s.seq, "resource_type": s.resource_type, "rolled_back": s.rolled_back_at is not None} for s in snaps
        ],
        "created_at": _iso(_now()),
    }


async def _ensure_handoff(db: AsyncSession, session: OnboardingSession, reason: str) -> str:
    if not session.handoff_reference_id:
        session.handoff_reference_id = "HO-" + secrets.token_hex(8).upper()
    session.handoff_bundle_json = await build_handoff_bundle(db, session, reason)
    flag_modified(session, "handoff_bundle_json")
    return session.handoff_reference_id


# ---------------------------------------------------------------- failure counting and expiry


async def record_failure(
    db: AsyncSession, session: OnboardingSession, *, step: str, error_code: str, message: str, http_status: int
) -> JSONResponse:
    """Count one step failure under the row lock; the second consecutive failure halts the session."""
    session.consecutive_failures += 1
    if session.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
        session.state = "halted_human_handoff"
        # Keep transient credentials strictly for rollback until rollback completes or they expire.
        session.pending_approval_json = None
        ref = await _ensure_handoff(db, session, f"{step} failed: {error_code}")
        await log_action(
            db,
            session,
            actor="system",
            action_type=step,
            status_="halted",
            summary=f"{step} failed twice in a row ({error_code}); session halted for human handoff",
            error_code=error_code,
        )
        await db.commit()
        await db.refresh(session)
        return _err(
            status.HTTP_409_CONFLICT,
            "session_halted",
            "the session was halted after two consecutive failures; contact support for help",
            handoff_bundle_id=ref,
        )
    await log_action(
        db,
        session,
        actor="system",
        action_type=step,
        status_="error",
        summary=f"{step} failed: {message}",
        error_code=error_code,
    )
    await db.commit()
    await db.refresh(session)
    return _err(http_status, error_code, message, consecutive_failures=session.consecutive_failures)


async def check_expiry(db: AsyncSession, session: OnboardingSession) -> JSONResponse | None:
    """Expire a session whose transient credentials passed their 60 minute TTL."""
    expires = _aware(session.creds_expires_at)
    if session.state == "halted_human_handoff":
        if session.encrypted_creds_blob is not None and expires is not None and expires <= _now():
            wipe_creds(session)
            await log_action(
                db,
                session,
                actor="system",
                action_type="expire",
                status_="ok",
                summary="retained store credentials expired on a halted session and were wiped",
            )
            await db.commit()
            await db.refresh(session)
        return None
    if session.state in TERMINAL_STATES:
        return None
    if session.encrypted_creds_blob is not None and expires is not None and expires <= _now():
        session.state = "expired"
        wipe_creds(session)
        session.pending_approval_json = None
        await log_action(
            db,
            session,
            actor="system",
            action_type="expire",
            status_="ok",
            summary="transient store credentials expired; session expired and credentials wiped",
        )
        await db.commit()
        await db.refresh(session)
        return _err(status.HTTP_409_CONFLICT, "session_expired", "the session expired; start a new setup session")
    return None


def _terminal_response(session: OnboardingSession) -> JSONResponse | None:
    if session.state == "halted_human_handoff":
        return _err(
            status.HTTP_409_CONFLICT,
            "session_halted",
            "the session is halted for human handoff",
            handoff_bundle_id=session.handoff_reference_id,
        )
    if session.state in TERMINAL_STATES:
        return _err(status.HTTP_409_CONFLICT, "invalid_state", f"the session is {session.state}")
    return None


# ---------------------------------------------------------------- approval tokens


def _approval_mac(session: OnboardingSession, token_hash: str) -> str:
    message = f"approval:{session.id}:{session.merchant_id}:{token_hash}".encode()
    return hmac.new(_creds_key(), message, "sha256").hexdigest()


def _approval_diffs(session: OnboardingSession, step_key: str) -> tuple[Any, Any]:
    if step_key == "promote":
        return {"environment": session.environment, "state": session.state}, {
            "environment": "mainnet",
            "state": "completed",
        }
    creds = decrypt_creds(session) or {}
    before = creds.get("plugin_settings") if session.platform == "woocommerce" else {}
    if session.platform == "woocommerce":
        after = {**(before if isinstance(before, dict) else {}), "enabled": "yes", "network": "testnet"}
    else:
        after = {"network": "testnet", "shopify_mode": session.shopify_mode or "pay_link"}
    return before if isinstance(before, dict) else {}, after


async def issue_approval(
    db: AsyncSession, session: OnboardingSession, *, step_key: str, body: dict[str, Any], preview: dict[str, Any]
) -> JSONResponse:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    expires = _now() + APPROVAL_TTL
    digest = payload_sha256(body)
    diff_before, diff_after = _approval_diffs(session, step_key)
    public = {
        "step_key": step_key,
        "target_action": step_key,
        "approval_token": token,
        "payload_sha256": digest,
        "payload_hash": digest,
        "expires_at": expires.isoformat(),
        "diff_before": diff_before,
        "diff_after": diff_after,
        "action_preview": preview,
        "request_body": {k: v for k, v in body.items() if k != "approval_token"},
    }
    session.pending_approval_json = {
        **public,
        "token_hash": token_hash,
        "mac": _approval_mac(session, token_hash),
    }
    flag_modified(session, "pending_approval_json")
    await log_action(
        db,
        session,
        actor="merchant",
        action_type=f"{step_key}_preview",
        status_="ok",
        summary=f"{step_key} preview prepared; waiting for merchant approval",
    )
    await db.commit()
    await db.refresh(session)
    return _ok({"approval_required": True, **public}, status.HTTP_428_PRECONDITION_REQUIRED)


def consume_approval(
    session: OnboardingSession, *, step_key: str, body: dict[str, Any], token: str
) -> JSONResponse | None:
    """Validate and burn the pending approval. Caller holds the row lock."""
    pending = session.pending_approval_json
    if not isinstance(pending, dict):
        return _err(status.HTTP_409_CONFLICT, "approval_not_requested", "request an approval preview first")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    stored_hash = str(pending.get("token_hash", ""))
    stored_mac = str(pending.get("mac", ""))
    if not hmac.compare_digest(stored_hash, token_hash) or not hmac.compare_digest(
        stored_mac, _approval_mac(session, token_hash)
    ):
        return _err(status.HTTP_403_FORBIDDEN, "approval_invalid", "the approval token is not valid for this session")
    if pending.get("step_key") != step_key:
        return _err(
            status.HTTP_403_FORBIDDEN, "approval_step_mismatch", "the approval token was issued for another step"
        )
    if not hmac.compare_digest(str(pending.get("payload_sha256", "")), payload_sha256(body)):
        return _err(
            status.HTTP_409_CONFLICT, "approval_payload_mismatch", "the request does not match the approved action"
        )
    try:
        expires = datetime.fromisoformat(str(pending.get("expires_at")))
    except ValueError:
        expires = _now()
    session.pending_approval_json = None  # single use: burned whether or not it is still fresh
    if (_aware(expires) or _now()) <= _now():
        return _err(status.HTTP_403_FORBIDDEN, "approval_expired", "the approval token expired; request a new preview")
    return None


# ---------------------------------------------------------------- WooCommerce plugin calls


def _pair_url(store_url: str) -> str:
    parts = urlsplit(store_url)
    return f"https://{parts.netloc}/?wc-api=kasgate_pair"


def _sign_pair(key: str, timestamp: str, nonce: str, body: bytes) -> str:
    message = timestamp.encode("ascii") + b"." + nonce.encode("ascii") + b"." + body
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


async def call_plugin(store_url: str, key: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    timestamp = str(int(_now().timestamp()))
    nonce = secrets.token_hex(16)
    headers = {
        "X-KasGate-Pair-Timestamp": timestamp,
        "X-KasGate-Pair-Nonce": nonce,
        "X-KasGate-Pair-Signature": _sign_pair(key, timestamp, nonce, body),
    }
    result = await post_store_json(_pair_url(store_url), body, headers)
    return result.status_code, parse_json_object(result.body)


def redact_woo_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (settings or {}).items():
        if key not in WOO_ALLOWED_KEYS:
            continue
        if key in WOO_SECRET_KEYS:
            out[key] = "set" if str(value or "").strip() else "unset"
        else:
            out[key] = str(value)[:200] if value is not None else None
    return out


# ---------------------------------------------------------------- Shopify helpers


def site_verification_token(session: OnboardingSession) -> str:
    mac = hmac.new(_creds_key(), f"site-verification:{session.id}:{session.merchant_id}".encode(), "sha256").hexdigest()
    return "kasgate-verify-" + mac[:32]


def shopify_oauth_state(session: OnboardingSession) -> str:
    mac = hmac.new(_creds_key(), f"shopify-state:{session.id}:{session.merchant_id}".encode(), "sha256").hexdigest()
    return f"{session.id.hex}.{mac[:32]}"


def verify_shopify_callback_hmac(secret: str, params: dict[str, str]) -> bool:
    given = params.get("hmac", "")
    message = "&".join(f"{k}={v}" for k, v in sorted(params.items()) if k not in {"hmac", "signature"})
    expected = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return bool(given) and hmac.compare_digest(expected, given.lower())


def shopify_scopes_ok(mode: str, scope: str) -> bool:
    granted = {s.strip() for s in scope.split(",") if s.strip()}
    allowed = SHOPIFY_SCOPES[mode]
    if not granted or not granted <= allowed:
        return False
    if mode == "partner_bridge":
        return "write_payment_sessions" in granted
    return "read_shop" in granted


# ---------------------------------------------------------------- request bodies


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: str = Field(max_length=32)
    store_url: str = Field(max_length=STORE_URL_MAX)
    shopify_mode: str | None = Field(default=None, max_length=32)


# ---------------------------------------------------------------- routes: config and sessions


def onboarding_enabled(settings: Settings) -> bool:
    """Enabled only when the flag is on, and on Mainnet only when explicitly allowed."""
    if not settings.gatekeeper_onboarding_enabled:
        return False
    return settings.kaspa_network == "kaspa:testnet-10" or settings.gatekeeper_onboarding_allow_mainnet


@router.get("/config")
async def onboarding_config() -> JSONResponse:
    settings = get_settings()
    return _ok(
        {
            "enabled": onboarding_enabled(settings),
            "network": _network_label(settings),
            "platforms": list(PLATFORMS),
        }
    )


async def _guard_enabled_write(
    redis: Redis, merchant: Merchant, rule: RateLimit = RATE_LIMIT_WRITE
) -> JSONResponse | None:
    if not onboarding_enabled(get_settings()):
        return _disabled()
    await enforce_rate_limit(redis, rule, str(merchant.id))
    return None


@router.post("/sessions")
async def create_session(request: Request, merchant: CurrentMerchant, db: DbSession, redis: RedisDep) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    body = await _read_json(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        parsed = SessionCreate.model_validate(body)
    except ValueError:
        return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_request", "platform and store_url are required")
    if parsed.platform not in PLATFORMS:
        return _err(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_platform", "platform must be woocommerce or shopify"
        )
    shopify_mode: str | None = None
    if parsed.platform == "shopify":
        shopify_mode = parsed.shopify_mode or "pay_link"
        if shopify_mode not in SHOPIFY_MODES:
            return _err(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "invalid_shopify_mode",
                "shopify_mode must be pay_link or partner_bridge",
            )
    elif parsed.shopify_mode is not None:
        return _err(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_shopify_mode", "shopify_mode only applies to shopify"
        )
    try:
        store_url = await validate_public_https_url(parsed.store_url)
    except StoreUrlError as exc:
        return _err(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.code, exc.message)
    session = OnboardingSession(
        id=uuid.uuid4(),
        merchant_id=merchant.id,
        platform=parsed.platform,
        shopify_mode=shopify_mode,
        environment="testnet",
        store_url=store_url,
        state="created",
        current_step="recon",
        consecutive_failures=0,
        ownership_verified=False,
    )
    db.add(session)
    await db.flush()
    await log_action(
        db, session, actor="merchant", action_type="create_session", status_="ok", summary="setup session created"
    )
    await db.commit()
    await db.refresh(session)
    data = await session_detail(db, session)
    if session.platform == "shopify":
        data["shopify_oauth_state"] = shopify_oauth_state(session)
        data["shopify_oauth_scopes"] = sorted(SHOPIFY_SCOPES[shopify_mode or "pay_link"])
    return _ok(data, status.HTTP_201_CREATED)


async def _owned(db: AsyncSession, raw_id: str, merchant: Merchant, *, lock: bool) -> OnboardingSession | None:
    sid = _parse_id(raw_id)
    if sid is None:
        return None
    return await (_load_locked(db, sid, merchant.id) if lock else _load(db, sid, merchant.id))


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, merchant: CurrentMerchant, db: DbSession) -> JSONResponse:
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    await check_expiry(db, session)
    return _ok(await session_detail(db, session))


@router.get("/sessions/{session_id}/events")
async def session_events(
    session_id: str,
    merchant: CurrentMerchant,
    db: DbSession,
    once: bool = Query(default=False),
) -> Any:
    session = await _owned(db, session_id, merchant, lock=False)
    if session is None:
        return _not_found()
    sid = session.id
    merchant_id = merchant.id
    bind = db.bind

    def _event(name: str, data: Any) -> str:
        return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"

    async def stream() -> AsyncIterator[str]:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        maker = async_sessionmaker(bind, expire_on_commit=False) if bind is not None else None
        last_seq = 0
        started = asyncio.get_running_loop().time()
        first = True
        while True:
            if maker is None:  # pragma: no cover
                break
            async with maker() as s:
                current = await _load(s, sid, merchant_id)
                if current is None:
                    yield _event("error", {"error": "not_found"})
                    return
                if first:
                    yield _event("session", session_json(current))
                    first = False
                for entry in await _action_log(s, sid):
                    if entry["seq"] > last_seq:
                        last_seq = entry["seq"]
                        yield _event("action", entry)
                state = current.state
            if once or state in TERMINAL_STATES:
                yield _event("end", {"state": state})
                return
            if asyncio.get_running_loop().time() - started >= SSE_MAX_SECONDS:
                yield _event("end", {"state": state, "reconnect": True})
                return
            yield ": heartbeat\n\n"
            await asyncio.sleep(SSE_POLL_SECONDS)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- recon


async def _detect_woo_plugin_endpoint(store_url: str) -> bool:
    try:
        result = await fetch_store_json(_pair_url(store_url))
    except StoreFetchError:
        return False
    data = parse_json_object(result.body)
    return result.status_code == 200 and data is not None and data.get("plugin") == "kasgate-pay-for-woocommerce"


@router.post("/sessions/{session_id}/recon")
async def recon(session_id: str, merchant: CurrentMerchant, db: DbSession, redis: RedisDep) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant, RATE_LIMIT_RECON)) is not None:
        return blocked
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    if (expired := await check_expiry(db, session)) is not None:
        return expired
    if (terminal := _terminal_response(session)) is not None:
        return terminal
    if session.state not in {"created", "recon_complete", "awaiting_plugin_install"}:
        return _err(
            status.HTTP_409_CONFLICT, "invalid_state", f"recon is not available while the session is {session.state}"
        )
    try:
        page = await fetch_store_html(session.store_url)
        if page.status_code >= 400:
            raise StoreFetchError("store_http_error", f"the store answered HTTP {page.status_code}")
    except StoreFetchError as exc:
        return await record_failure(
            db,
            session,
            step="recon",
            error_code=exc.code,
            message=exc.message,
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    facts = parse_recon(page.body, final_url=page.url, expected_platform=session.platform)
    del page
    if session.platform == "woocommerce" and not facts.plugin_detected:
        facts.plugin_detected = await _detect_woo_plugin_endpoint(session.store_url)
    facts_dict = facts.as_dict()
    guidance: str | None = None
    if session.platform == "woocommerce" and not facts.plugin_detected:
        session.state = "awaiting_plugin_install"
        session.current_step = "install_plugin"
        guidance = PLUGIN_INSTALL_GUIDANCE
        summary = "recon finished; KasGate Pay for WooCommerce was not detected"
    else:
        session.state = "recon_complete"
        session.current_step = "verify_ownership"
        summary = "recon finished; store facts collected"
    session.consecutive_failures = 0
    await log_action(db, session, actor="merchant", action_type="recon", status_="ok", summary=summary)
    await db.commit()
    await db.refresh(session)
    return _ok({"session": session_json(session), "recon": facts_dict, "install_guidance": guidance})


# ---------------------------------------------------------------- ownership verification


async def _verify_woocommerce(
    session: OnboardingSession, body: dict[str, Any]
) -> tuple[dict[str, Any] | None, str, str]:
    code = body.get("pairing_code")
    if not isinstance(code, str) or not (16 <= len(code.strip()) <= 128) or not code.strip().isascii():
        return None, "invalid_pairing_code", "pairing_code is required"
    code = code.strip()
    try:
        status_code, data = await call_plugin(
            session.store_url, code, {"action": "pair", "session_id": str(session.id), "pairing_code": code}
        )
    except StoreFetchError as exc:
        return None, exc.code, exc.message
    if status_code != 200 or data is None or data.get("ok") is not True:
        return None, "pairing_rejected", "the store rejected the pairing code"
    secret = data.get("session_secret")
    if not isinstance(secret, str) or not (32 <= len(secret) <= 128):
        return None, "pairing_rejected", "the store did not return a session key"
    settings = data.get("settings")
    creds = {
        "kind": "woocommerce",
        "session_secret": secret,
        "plugin_settings": redact_woo_settings(settings if isinstance(settings, dict) else {}),
        "hpos_enabled": data.get("hpos_enabled") if isinstance(data.get("hpos_enabled"), bool) else None,
    }
    return creds, "", ""


async def _verify_shopify(session: OnboardingSession, body: dict[str, Any]) -> tuple[dict[str, Any] | None, str, str]:
    method = body.get("method") or ("oauth" if body.get("code") else "meta_tag")
    mode = session.shopify_mode or "pay_link"
    if method == "meta_tag":
        if mode == "partner_bridge":
            return None, "oauth_required", "partner bridge mode requires the Shopify OAuth proof"
        try:
            page = await fetch_store_html(session.store_url)
        except StoreFetchError as exc:
            return None, exc.code, exc.message
        tokens = extract_verification_tokens(page.body)
        del page
        expected = site_verification_token(session)
        if not any(hmac.compare_digest(t, expected) for t in tokens):
            return None, "meta_tag_not_found", "the kasgate site verification meta tag was not found on the store"
        return {"kind": "shopify", "method": "meta_tag", "mode": mode}, "", ""
    if method != "oauth":
        return None, "invalid_method", "method must be meta_tag or oauth"
    settings = get_settings()
    if not settings.shopify_onboarding_api_secret or not settings.shopify_onboarding_api_key:
        return None, "shopify_oauth_unavailable", "Shopify OAuth is not configured on this gateway"
    params_raw = body.get("callback_query")
    if isinstance(params_raw, str):
        params = dict(parse_qsl(params_raw.lstrip("?"), keep_blank_values=True))
    else:
        params = {k: str(body[k]) for k in ("code", "shop", "state", "hmac", "timestamp", "host") if k in body}
    state = params.get("state", "")
    if not hmac.compare_digest(state, shopify_oauth_state(session)):
        return None, "oauth_state_mismatch", "the OAuth state does not belong to this session"
    secret = settings.shopify_onboarding_api_secret.get_secret_value()
    if not verify_shopify_callback_hmac(secret, params):
        return None, "oauth_hmac_invalid", "the Shopify callback signature is not valid"
    shop = params.get("shop", "")
    store_host = (urlsplit(session.store_url).hostname or "").lower()
    if not SHOP_DOMAIN_RE.fullmatch(shop):
        return None, "oauth_shop_invalid", "shop must be a lowercase *.myshopify.com domain"
    if store_host.endswith(".myshopify.com") and shop != store_host:
        return None, "oauth_shop_mismatch", "the Shopify shop does not match this session"
    code = params.get("code", "")
    if not code:
        return None, "oauth_code_missing", "the Shopify callback did not include a code"
    try:
        result = await post_store_json(
            f"https://{shop}/admin/oauth/access_token",
            json.dumps(
                {"client_id": settings.shopify_onboarding_api_key, "client_secret": secret, "code": code}
            ).encode(),
            {},
        )
    except StoreFetchError as exc:
        return None, exc.code, exc.message
    data = parse_json_object(result.body)
    if result.status_code != 200 or data is None or not isinstance(data.get("access_token"), str):
        return None, "oauth_exchange_failed", "Shopify did not issue an access token"
    scope = str(data.get("scope", ""))
    if not shopify_scopes_ok(mode, scope):
        return None, "oauth_scope_rejected", "the granted Shopify scopes are not allowed for this mode"
    if not store_host.endswith(".myshopify.com"):
        # Custom domain: the OAuth shop must own store_host as its primary or myshopify domain.
        try:
            info = await fetch_store_json(
                f"https://{shop}/admin/api/2025-01/shop.json",
                {"X-Shopify-Access-Token": str(data["access_token"])},
            )
        except StoreFetchError as exc:
            return None, exc.code, exc.message
        shop_info = parse_json_object(info.body)
        shop_obj = shop_info.get("shop") if isinstance(shop_info, dict) else None
        domains = set()
        if isinstance(shop_obj, dict):
            for key in ("domain", "myshopify_domain"):
                value = shop_obj.get(key)
                if isinstance(value, str):
                    domains.add(value.strip().lower())
        if info.status_code != 200 or store_host not in domains:
            return None, "oauth_domain_mismatch", "the Shopify shop is not connected to this store domain"
    return (
        {
            "kind": "shopify",
            "method": "oauth",
            "mode": mode,
            "shop": shop,
            "scope": scope,
            "access_token": data["access_token"],
        },
        "",
        "",
    )


@router.post("/sessions/{session_id}/verify-ownership")
async def verify_ownership(
    session_id: str, request: Request, merchant: CurrentMerchant, db: DbSession, redis: RedisDep
) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    body = await _read_json(request)
    if isinstance(body, JSONResponse):
        return body
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    if (expired := await check_expiry(db, session)) is not None:
        return expired
    if (terminal := _terminal_response(session)) is not None:
        return terminal
    if session.state not in {"recon_complete", "ownership_verified"}:
        if session.state == "awaiting_plugin_install":
            return _err(
                status.HTTP_409_CONFLICT, "plugin_required", "install and activate the KasGate plugin, then run recon"
            )
        return _err(
            status.HTTP_409_CONFLICT,
            "invalid_state",
            f"ownership cannot be verified while the session is {session.state}",
        )
    if session.platform == "woocommerce":
        creds, code, message = await _verify_woocommerce(session, body)
    else:
        creds, code, message = await _verify_shopify(session, body)
    if creds is None:
        http_status = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if code == "shopify_oauth_unavailable"
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        if code in {"invalid_pairing_code", "invalid_method", "oauth_required", "shopify_oauth_unavailable"}:
            return _err(http_status, code, message)
        return await record_failure(
            db, session, step="verify_ownership", error_code=code, message=message, http_status=http_status
        )
    session.encrypted_creds_blob = encrypt_creds(session, creds)
    session.creds_expires_at = _now() + CREDS_TTL
    session.ownership_verified = True
    session.state = "ownership_verified"
    session.current_step = "apply"
    session.consecutive_failures = 0
    await log_action(
        db,
        session,
        actor="merchant",
        action_type="verify_ownership",
        status_="ok",
        summary=f"store ownership verified via {creds.get('method', 'plugin pairing')}",
    )
    await db.commit()
    await db.refresh(session)
    return _ok({"session": session_json(session)})


# ---------------------------------------------------------------- apply (Testnet)


def _apply_preview(session: OnboardingSession) -> dict[str, Any]:
    if session.platform == "woocommerce":
        writes = [
            {"target": WOO_SETTINGS_OPTION, "change": "set network to testnet and enable KasGate Pay"},
            {"target": "kasgate_webhook", "change": "create a Testnet webhook for the store webhook URL"},
        ]
    elif (session.shopify_mode or "pay_link") == "pay_link":
        writes = [
            {"target": "kasgate_pay_link", "change": "create a Testnet Pay link (no store writes)"},
            {"target": "kasgate_webhook", "change": "create a Testnet webhook record for Pay events"},
        ]
    else:
        writes = [{"target": "shopify_payment_session", "change": "prepare the partner bridge pinned to Testnet"}]
    return {"step_key": "apply", "environment": "testnet", "writes": writes}


async def _create_pay_link(db: AsyncSession, session: OnboardingSession) -> PayLink:
    link = PayLink(
        id=uuid.uuid4(),
        merchant_id=session.merchant_id,
        slug=f"setup-{secrets.token_hex(6)}",
        title="Store setup test payment",
        description="Testnet payment link created by guided store setup",
        amount_mode="custom",
        fiat_currency="USD",
        settlement_asset="KAS",
        reusable=True,
        is_active=True,
    )
    db.add(link)
    await db.flush()
    return link


async def _create_webhook(db: AsyncSession, session: OnboardingSession, url: str) -> tuple[Webhook, str]:
    secret = "whsec_" + secrets.token_urlsafe(32)
    hook = Webhook(
        id=uuid.uuid4(),
        merchant_id=session.merchant_id,
        url=url,
        description="Created by guided store setup",
        event_types=["payment.detected", "payment.confirmed", "settlement.completed", "payment.expired"],
        secret_encrypted=encrypt_secret(secret),
        secret_prefix=secret[:12],
        is_active=True,
    )
    db.add(hook)
    await db.flush()
    return hook, secret


@router.post("/sessions/{session_id}/apply")
async def apply_step(
    session_id: str, request: Request, merchant: CurrentMerchant, db: DbSession, redis: RedisDep
) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    body = await _read_json(request)
    if isinstance(body, JSONResponse):
        return body
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    if (expired := await check_expiry(db, session)) is not None:
        return expired
    if (terminal := _terminal_response(session)) is not None:
        return terminal
    if session.state != "ownership_verified":
        return _err(
            status.HTTP_409_CONFLICT, "invalid_state", f"apply needs verified ownership; session is {session.state}"
        )
    token = body.get("approval_token")
    if not isinstance(token, str) or not token:
        return await issue_approval(db, session, step_key="apply", body=body, preview=_apply_preview(session))
    if (bad := consume_approval(session, step_key="apply", body=body, token=token)) is not None:
        await db.commit()
        await db.refresh(session)
        return bad

    creds = decrypt_creds(session)
    if creds is None:
        return await record_failure(
            db,
            session,
            step="apply",
            error_code="credentials_unavailable",
            message="store credentials are unavailable; verify ownership again",
            http_status=status.HTTP_409_CONFLICT,
        )
    result: dict[str, Any] = {"environment": "testnet"}
    parts = urlsplit(session.store_url)
    origin = f"https://{parts.netloc}"
    failure: tuple[str, str] | None = None

    if session.platform == "woocommerce":
        hook, hook_secret = await _create_webhook(db, session, f"{origin}/?wc-api=kasgate_pay_webhook")
        await add_snapshot(
            db,
            session,
            resource_type="kasgate_webhook",
            resource_id=str(hook.id),
            before=None,
            after={"is_active": True},
        )
        desired = {"enabled": "yes", "network": "testnet", "webhook_secret": hook_secret}
        try:
            code, data = await call_plugin(
                session.store_url,
                str(creds.get("session_secret", "")),
                {"action": "apply", "session_id": str(session.id), "settings": desired},
            )
        except StoreFetchError as exc:
            code, data = 0, {"error": exc.code}
        if code != 200 or data is None or data.get("ok") is not True:
            failure = ("plugin_apply_failed", "the store plugin did not apply the Testnet settings")
        else:
            before = data.get("before") if isinstance(data.get("before"), dict) else {}
            after = data.get("after") if isinstance(data.get("after"), dict) else {}
            await add_snapshot(
                db,
                session,
                resource_type="woocommerce_settings",
                resource_id=WOO_SETTINGS_OPTION,
                before=redact_woo_settings(before),
                after=redact_woo_settings(after),
            )
            result["webhook_id"] = str(hook.id)
            result["webhook_url"] = hook.url
            result["store_settings"] = redact_woo_settings(after)
    else:
        link = await _create_pay_link(db, session)
        pay_url = f"https://testnet.kasgate.app/pay/{link.slug}"
        await add_snapshot(
            db,
            session,
            resource_type="kasgate_pay_link",
            resource_id=str(link.id),
            before=None,
            after={"slug": link.slug, "is_active": True},
        )
        hook, _ = await _create_webhook(db, session, f"{origin}/")
        await add_snapshot(
            db,
            session,
            resource_type="kasgate_webhook",
            resource_id=str(hook.id),
            before=None,
            after={"is_active": True},
        )
        mode = session.shopify_mode or "pay_link"
        if mode == "partner_bridge":
            await add_snapshot(
                db,
                session,
                resource_type="shopify_payment_session",
                resource_id=str(session.id),
                before=None,
                after={"network": "testnet", "mode": mode},
            )
        result.update(
            {
                "pay_link_id": str(link.id),
                "pay_url": pay_url,
                "webhook_id": str(hook.id),
                "shopify_mode": mode,
                "snippet": f'<a href="{pay_url}" rel="noopener">Pay with Kaspa via KasGate</a>',
                "network": "testnet",
            }
        )
    if failure is not None:
        # Keep the webhook snapshot so rollback can revoke it, then count the failure.
        await db.flush()
        return await record_failure(
            db,
            session,
            step="apply",
            error_code=failure[0],
            message=failure[1],
            http_status=status.HTTP_502_BAD_GATEWAY,
        )
    session.state = "applied_testnet"
    session.current_step = "verify_testnet"
    session.environment = "testnet"
    session.consecutive_failures = 0
    await log_action(
        db,
        session,
        actor="merchant",
        action_type="apply",
        status_="ok",
        summary="Testnet setup applied after merchant approval",
    )
    await db.commit()
    await db.refresh(session)
    return _ok({"session": session_json(session), "applied": result})


# ---------------------------------------------------------------- verify Testnet payment


async def _find_testnet_payment(db: AsyncSession, merchant_id: uuid.UUID, tx_id: str) -> bool:
    if get_settings().kaspa_network != "kaspa:testnet-10":
        return False
    order = await db.scalar(
        select(PayOrder.id).where(
            PayOrder.merchant_id == merchant_id,
            PayOrder.kas_tx_id == tx_id,
            PayOrder.status == "settled",
            PayOrder.demo.is_(False),
        )
    )
    if order is not None:
        return True
    settlement = await db.scalar(
        select(Settlement.id).where(
            Settlement.merchant_id == merchant_id,
            Settlement.tx_id == tx_id,
            Settlement.status == SettlementStatus.SETTLED,
        )
    )
    return settlement is not None


@router.post("/sessions/{session_id}/verify-testnet")
async def verify_testnet(
    session_id: str, request: Request, merchant: CurrentMerchant, db: DbSession, redis: RedisDep
) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    body = await _read_json(request)
    if isinstance(body, JSONResponse):
        return body
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    if (expired := await check_expiry(db, session)) is not None:
        return expired
    if (terminal := _terminal_response(session)) is not None:
        return terminal
    if session.state != "applied_testnet":
        return _err(
            status.HTTP_409_CONFLICT,
            "invalid_state",
            f"verify testnet needs an applied setup; session is {session.state}",
        )
    tx_id = body.get("tx_id", body.get("testnet_tx_id"))
    if not isinstance(tx_id, str) or not re.fullmatch(TX_ID_RE, tx_id.strip().lower()):
        return _err(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_tx_id", "tx_id must be a 64 character hex transaction id"
        )
    tx_id = tx_id.strip().lower()
    if not await _find_testnet_payment(db, merchant.id, tx_id):
        return await record_failure(
            db,
            session,
            step="verify_testnet",
            error_code="testnet_payment_not_found",
            message="no settled Testnet payment of this merchant matches tx_id",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    session.testnet_tx_id = tx_id
    session.state = "testnet_verified"
    session.current_step = "promote"
    session.consecutive_failures = 0
    await log_action(
        db, session, actor="merchant", action_type="verify_testnet", status_="ok", summary="Testnet payment verified"
    )
    await db.commit()
    await db.refresh(session)
    return _ok({"session": session_json(session)})


# ---------------------------------------------------------------- promote to Mainnet


def _mainnet_payout_ok(merchant: Merchant) -> bool:
    address = (merchant.kaspa_address or "").strip()
    if not address.startswith("kaspa:"):
        return False
    try:
        validate_settlement_address("KAS", "kaspa", address, network="kaspa:mainnet")
    except SettlementAddressError:
        return False
    return True


@router.post("/sessions/{session_id}/promote")
async def promote(
    session_id: str, request: Request, merchant: CurrentMerchant, db: DbSession, redis: RedisDep
) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    body = await _read_json(request)
    if isinstance(body, JSONResponse):
        return body
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    if (expired := await check_expiry(db, session)) is not None:
        return expired
    if (terminal := _terminal_response(session)) is not None:
        return terminal
    missing: list[str] = []
    if session.state != "testnet_verified":
        missing.append("testnet_verified")
    if not session.testnet_tx_id:
        missing.append("testnet_tx_id")
    if merchant.email_verified_at is None:
        missing.append("email_verified")
    if not _mainnet_payout_ok(merchant):
        missing.append("mainnet_payout_address")
    if missing:
        return _err(
            status.HTTP_409_CONFLICT,
            "promotion_precondition_missing",
            "Mainnet promotion is blocked until every precondition is met",
            missing=missing,
        )
    token = body.get("approval_token")
    if not isinstance(token, str) or not token:
        preview = {
            "step_key": "promote",
            "environment": "mainnet",
            "writes": [{"target": "onboarding_session", "change": "switch this setup to Mainnet and finish"}],
        }
        return await issue_approval(db, session, step_key="promote", body=body, preview=preview)
    if (bad := consume_approval(session, step_key="promote", body=body, token=token)) is not None:
        await db.commit()
        await db.refresh(session)
        return bad
    if session.platform == "woocommerce" and session.encrypted_creds_blob is not None:
        creds = decrypt_creds(session)
        if creds is not None:
            try:
                await call_plugin(
                    session.store_url,
                    str(creds.get("session_secret", "")),
                    {"action": "complete", "session_id": str(session.id)},
                )
            except StoreFetchError:
                await log_action(
                    db,
                    session,
                    actor="system",
                    action_type="revoke_pairing",
                    status_="skipped",
                    summary="store pairing key could not be revoked; it expires on its own within 60 minutes",
                )
    session.environment = "mainnet"
    session.state = "completed"
    session.current_step = "done"
    session.consecutive_failures = 0
    wipe_creds(session)
    await log_action(
        db,
        session,
        actor="merchant",
        action_type="promote",
        status_="ok",
        summary="setup promoted to Mainnet; credentials wiped",
    )
    await db.commit()
    await db.refresh(session)
    return _ok({"session": session_json(session)})


# ---------------------------------------------------------------- rollback


_CLEANUP_TEXT: Final[dict[str, str]] = {
    "woocommerce_settings": "Open WooCommerce, Settings, Payments, KasGate Pay and restore your previous settings.",
    "shopify_payment_session": "Remove the KasGate partner bridge configuration from your Shopify admin.",
}


async def _revoke_kasgate_resource(db: AsyncSession, snap: OnboardingSnapshot, merchant_id: uuid.UUID) -> None:
    rid = _parse_id(snap.resource_id)
    if rid is None:
        return
    if snap.resource_type == "kasgate_pay_link":
        link = await db.get(PayLink, rid)
        if link is not None and link.merchant_id == merchant_id:
            link.is_active = False
    elif snap.resource_type == "kasgate_webhook":
        hook = await db.get(Webhook, rid)
        if hook is not None and hook.merchant_id == merchant_id:
            hook.is_active = False


@router.post("/sessions/{session_id}/rollback")
async def rollback(session_id: str, merchant: CurrentMerchant, db: DbSession, redis: RedisDep) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    snaps = await _snapshots(db, session.id)
    if session.state == "rolled_back":
        wipe_creds(session)
        await db.commit()
        await db.refresh(session)
        return _ok({"status": "rolled_back", "reverted": [], "failed": [], "manual_cleanup_steps": []})
    pending = [s for s in snaps if s.rolled_back_at is None]
    if session.state == "partial_rollback" and not pending:
        wipe_creds(session)
        await db.commit()
        await db.refresh(session)
        return _ok({"status": "partial_rollback", "reverted": [], "failed": [], "manual_cleanup_steps": []})

    creds = decrypt_creds(session) if session.encrypted_creds_blob is not None else None
    expires = _aware(session.creds_expires_at)
    if creds is not None and expires is not None and expires <= _now():
        creds = None
    reverted: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    manual: list[dict[str, str]] = []
    for snap in sorted(pending, key=lambda s: s.seq, reverse=True):
        entry = {"seq": snap.seq, "resource_type": snap.resource_type, "resource_id": snap.resource_id}
        if snap.resource_type in {"kasgate_pay_link", "kasgate_webhook"}:
            await _revoke_kasgate_resource(db, snap, merchant.id)
            snap.rolled_back_at = _now()
            reverted.append(entry)
            continue
        ok = False
        if snap.resource_type == "woocommerce_settings" and creds is not None:
            try:
                code, data = await call_plugin(
                    session.store_url,
                    str(creds.get("session_secret", "")),
                    {"action": "rollback", "session_id": str(session.id)},
                )
                ok = code == 200 and data is not None and data.get("ok") is True
            except StoreFetchError:
                ok = False
        if ok:
            snap.rolled_back_at = _now()
            reverted.append(entry)
        else:
            failed.append(entry)
            manual.append(
                {
                    "target": snap.resource_type,
                    "instruction": _CLEANUP_TEXT.get(snap.resource_type, "Review this resource in your store admin."),
                }
            )
    if creds is not None and session.platform == "woocommerce":
        with contextlib.suppress(StoreFetchError):
            await call_plugin(
                session.store_url,
                str(creds.get("session_secret", "")),
                {"action": "revoke", "session_id": str(session.id)},
            )
    wipe_creds(session)
    session.pending_approval_json = None
    partial = bool(failed)
    session.state = "partial_rollback" if partial else "rolled_back"
    session.current_step = "rollback"
    await log_action(
        db,
        session,
        actor="merchant",
        action_type="rollback",
        status_="error" if partial else "ok",
        summary=(
            f"rollback finished with {len(failed)} resource(s) needing manual cleanup; "
            "KasGate resources revoked and credentials wiped"
            if partial
            else "rollback finished; all changes reverted and credentials wiped"
        ),
        error_code="partial_rollback" if partial else None,
    )
    await db.commit()
    await db.refresh(session)
    return _ok(
        {
            "status": "partial_rollback" if partial else "rolled_back",
            "reverted": reverted,
            "failed": failed,
            "manual_cleanup_steps": manual,
        }
    )


# ---------------------------------------------------------------- handoff


@router.post("/sessions/{session_id}/handoff")
async def handoff(
    session_id: str, merchant: CurrentMerchant, db: DbSession, redis: RedisDep, http_client: HttpClient
) -> JSONResponse:
    if (blocked := await _guard_enabled_write(redis, merchant)) is not None:
        return blocked
    session = await _owned(db, session_id, merchant, lock=True)
    if session is None:
        return _not_found()
    ref = await _ensure_handoff(db, session, "merchant requested human help")
    session.pending_approval_json = None
    if session.state not in {"completed", "rolled_back", "partial_rollback"}:
        session.state = "halted_human_handoff"
        # Credentials stay only so rollback can still restore the store; they are never returned.
    else:
        wipe_creds(session)
    session.current_step = "handoff"
    await log_action(
        db,
        session,
        actor="merchant",
        action_type="handoff",
        status_="ok",
        summary="diagnostic bundle saved for support",
    )
    await db.commit()
    await db.refresh(session)
    support = get_settings().onboarding_support_email
    delivered = False
    try:
        await _deliver_email(
            http_client,
            redis,
            to_email=support,
            subject=f"KasGate store setup handoff {ref}",
            text_body=(
                "A merchant asked for help with guided store setup.\n"
                f"Reference: {ref}\nPlatform: {session.platform}\nState: {session.state}\n"
            ),
        )
        delivered = True
    except Exception:  # noqa: BLE001 - the bundle is saved even when mail is unavailable
        logger.warning("onboarding handoff email not delivered for %s", ref)
    return _ok({"handoff_reference_id": ref, "support_email": support, "email_delivered": delivered})
