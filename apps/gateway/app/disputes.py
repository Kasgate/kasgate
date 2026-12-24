"""Receipt-backed disputes (POST /v1/disputes) with BIP-340 verification, replay protection, and circuit breaking."""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_routes import DIRECTORY_CACHE_KEY
from app.config import get_settings
from app.deps import get_db_session, get_redis
from app.models import Channel, Endpoint, EndpointDispute, PrepaidDebit, Settlement
from app.pricing_abuse import (
    NoOpSlashingHook,
    SlashingHook,
    VerifiedDisputeEvent,
    format_iso_utc,
    is_endpoint_circuit_broken,
)
from app.receipts import (
    RECEIPT_SCHEME_V2,
    ReceiptVerificationError,
    current_key_id,
    receipt_digest,
    verify_receipt,
)
from app.security import RATE_LIMIT_UNPAID_PROXY, limit_by_ip
from app.x402_v2 import canonical_json

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["disputes"])

DisputeReason = Literal[
    "malformed_response",
    "schema_violation",
    "sla_timeout",
    "price_bait_and_switch",
]

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class DisputeCreateRequest(BaseModel):
    """Strict request body for POST /v1/disputes."""

    model_config = ConfigDict(extra="forbid")

    receipt: dict[str, Any]
    reason: DisputeReason
    details: str | None = Field(default=None, max_length=1000)

    @field_validator("details")
    @classmethod
    def _clean_details(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _CONTROL_CHARS_RE.search(value):
            raise ValueError("details must not contain control characters")
        cleaned = value.strip()
        return cleaned if cleaned else None


class DisputeCreateResponse(BaseModel):
    """Response returned when a verified receipt-backed dispute is recorded."""

    dispute_id: str
    endpoint_slug: str
    receipt_id: str
    reason: DisputeReason
    reputation_score: int
    circuit_broken: bool
    circuit_broken_until: str | None
    distinct_payers_in_window: int
    created_at: str


def _dispute_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "code": code, "message": message},
    )


def _extract_proof_keys(verified: dict[str, Any]) -> tuple[str, str | None] | None:
    txid_raw = verified.get("txid")
    if isinstance(txid_raw, str) and txid_raw:
        payment_id: str | None = None
        stable = verified.get("stablecoin_settlement")
        if isinstance(stable, dict) and isinstance(stable.get("settlement_id"), str):
            payment_id = stable["settlement_id"]
        else:
            kusdt = verified.get("kusdt_settlement")
            if isinstance(kusdt, dict) and isinstance(kusdt.get("txid"), str):
                payment_id = f"kusdt:{kusdt['txid']}:{kusdt.get('output_index', 0)}"
            elif txid_raw.startswith("prepaid:"):
                payment_id = txid_raw
        return txid_raw, payment_id
    channel_id = verified.get("channel_id")
    sequence = verified.get("sequence")
    if isinstance(channel_id, str) and channel_id and isinstance(sequence, int) and not isinstance(sequence, bool):
        return f"channel:{channel_id}:{sequence}", channel_id
    return None


async def _derive_payer_key(
    session: AsyncSession,
    endpoint: Endpoint,
    proof_txid: str,
    verified: dict[str, Any],
) -> str:
    """Derive payer_key exclusively from gateway-recorded settlement state (never caller-supplied headers).

    Receipts without a recorded distinct payer collapse into a shared endpoint-scoped bucket so no single
    actor can sybil-multiply distinct payer counts.
    """
    if _HEX64_RE.fullmatch(proof_txid):
        payer = (
            await session.execute(
                select(Settlement.payer_address)
                .where(Settlement.tx_id == proof_txid, Settlement.endpoint_id == endpoint.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(payer, str) and payer:
            return f"addr:{payer}"
        return f"unmatched_payer:{endpoint.id}"

    if proof_txid.startswith("prepaid:"):
        raw_debit_id = proof_txid.removeprefix("prepaid:")
        try:
            debit_uuid = uuid.UUID(raw_debit_id)
        except ValueError:
            return f"unmatched_payer:{endpoint.id}"
        payer = (
            await session.execute(
                select(PrepaidDebit.payer_address)
                .where(PrepaidDebit.id == debit_uuid, PrepaidDebit.endpoint_id == endpoint.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(payer, str) and payer:
            return f"addr:{payer}"
        return f"unmatched_payer:{endpoint.id}"

    if proof_txid.startswith("channel:"):
        channel_id = verified.get("channel_id")
        if isinstance(channel_id, str) and channel_id:
            buyer_pubkey = (
                await session.execute(select(Channel.buyer_pubkey).where(Channel.covenant_id == channel_id).limit(1))
            ).scalar_one_or_none()
            if isinstance(buyer_pubkey, str) and buyer_pubkey:
                return f"channel_buyer:{buyer_pubkey}"
    return f"unmatched_payer:{endpoint.id}"


@router.post(
    "/disputes",
    status_code=status.HTTP_201_CREATED,
    response_model=DisputeCreateResponse,
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))],
)
async def create_dispute(
    payload: DisputeCreateRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    """Verify a signed kasgate-receipt-v2, record a dispute with replay protection, and update circuit breaker."""
    settings = get_settings()
    verifier_key = current_key_id(settings)
    if verifier_key is None:
        return _dispute_error(503, "receipt_verifier_unavailable", "gateway receipt verifier key is not configured")

    if payload.receipt.get("scheme") != RECEIPT_SCHEME_V2:
        return _dispute_error(
            400,
            "invalid_receipt_signature",
            f"disputes require a signed {RECEIPT_SCHEME_V2} receipt",
        )

    try:
        verified = verify_receipt(
            payload.receipt,
            pubkeys=[verifier_key],
            network=settings.kaspa_network,
        )
    except ReceiptVerificationError as exc:
        return _dispute_error(400, "invalid_receipt_signature", str(exc))

    response_sha256 = verified.get("response_sha256")
    if not isinstance(response_sha256, str) or not _HEX64_RE.fullmatch(response_sha256):
        return _dispute_error(400, "invalid_receipt_signature", "receipt is missing a valid response_sha256")

    proof = _extract_proof_keys(verified)
    if proof is None:
        return _dispute_error(400, "invalid_receipt_signature", "receipt is missing a valid payment proof")
    proof_txid, payment_id = proof

    slug = verified.get("endpoint_slug")
    if not isinstance(slug, str) or not slug:
        return _dispute_error(400, "invalid_receipt_signature", "receipt is missing endpoint_slug")

    endpoint = (
        await session.execute(
            select(Endpoint)
            .where(Endpoint.slug == slug, Endpoint.is_active.is_(True))
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if endpoint is None:
        return _dispute_error(404, "endpoint_not_found", f"no active endpoint with slug '{slug}'")

    signed_fields = {k: v for k, v in payload.receipt.items() if k != "gateway_signature"}
    receipt_id = receipt_digest(signed_fields).hex()
    receipt_sha256 = hashlib.sha256(canonical_json(payload.receipt).encode("utf-8")).hexdigest()

    payer_key = await _derive_payer_key(session, endpoint, proof_txid, verified)
    now = datetime.now(UTC)
    dispute = EndpointDispute(
        id=uuid.uuid4(),
        endpoint_id=endpoint.id,
        receipt_id=receipt_id,
        payment_id=payment_id,
        txid=proof_txid,
        payer_key=payer_key,
        reason=payload.reason,
        details=payload.details,
        receipt_sha256=receipt_sha256,
        created_at=now,
    )
    session.add(dispute)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        return _dispute_error(409, "dispute_already_filed", "a dispute has already been filed for this receipt")

    endpoint.reputation_score = max(0, min(100, endpoint.reputation_score - settings.dispute_reputation_penalty))

    window_start = now - timedelta(seconds=settings.dispute_circuit_breaker_window_seconds)
    distinct_payers = int(
        (
            await session.execute(
                select(func.count(func.distinct(EndpointDispute.payer_key))).where(
                    EndpointDispute.endpoint_id == endpoint.id,
                    EndpointDispute.created_at >= window_start,
                )
            )
        ).scalar_one()
    )

    if distinct_payers >= settings.dispute_circuit_breaker_min_payers:
        target_until = now + timedelta(seconds=settings.dispute_circuit_breaker_duration_seconds)
        current_until = endpoint.circuit_broken_until
        if current_until is not None and current_until.tzinfo is None:
            current_until = current_until.replace(tzinfo=UTC)
        endpoint.circuit_broken_until = max(current_until, target_until) if current_until is not None else target_until

    await session.commit()
    await session.refresh(endpoint)

    try:
        await redis.delete(DIRECTORY_CACHE_KEY)
    except RedisError:
        logger.warning("failed to invalidate directory cache after dispute", exc_info=True)

    circuit_broken = is_endpoint_circuit_broken(endpoint, now=now)
    hook_candidate = getattr(request.app.state, "slashing_hook", None)
    hook: SlashingHook = hook_candidate if isinstance(hook_candidate, SlashingHook) else NoOpSlashingHook()
    event = VerifiedDisputeEvent(
        dispute_id=dispute.id,
        endpoint_id=endpoint.id,
        endpoint_slug=endpoint.slug,
        receipt_id=receipt_id,
        txid=proof_txid,
        payer_key=payer_key,
        reason=payload.reason,
        reputation_score=endpoint.reputation_score,
        circuit_broken=circuit_broken,
        circuit_broken_until=endpoint.circuit_broken_until if circuit_broken else None,
        created_at=now,
    )
    try:
        await hook.on_verified_dispute(event)
    except Exception:
        logger.exception("slashing hook failed for dispute %s", dispute.id)

    body = DisputeCreateResponse(
        dispute_id=str(dispute.id),
        endpoint_slug=endpoint.slug,
        receipt_id=receipt_id,
        reason=payload.reason,
        reputation_score=endpoint.reputation_score,
        circuit_broken=circuit_broken,
        circuit_broken_until=format_iso_utc(endpoint.circuit_broken_until) if circuit_broken else None,
        distinct_payers_in_window=distinct_payers,
        created_at=format_iso_utc(now) or now.isoformat(),
    )
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=body.model_dump(mode="json"))
