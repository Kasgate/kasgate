"""kasgate-receipt-v1: signed delivery attestations (docs/CONTRACTS.md).

A receipt binds one settled payment to the request fingerprint and the exact response body the gateway sent.
On-chain and prepaid receipts bind a `txid`; channel-paid receipts bind `{channel_id, sequence, settled_sompi}`
with `payment_kind: "channel"` and no `txid`. Both are signed with BIP-340 Schnorr over the BIP-340 tagged hash
`KasGate-Receipt-v1` of the RFC 8785 (JCS) bytes of the canonical object; `gateway_signature` is a sibling field
and is not signed. Receipts are kept in Redis for 8 days (no table, so no migration).
"""

import hashlib
import logging
import os
import re
from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.types import Receive, Scope, Send

from app.bip340 import public_key_from_secret, sign_schnorr, tagged_hash
from app.config import Settings, get_settings
from app.deps import get_redis
from app.schemas import (
    HEADER_PAYMENT_RESPONSE,
    HEADER_PREPAID_RECEIPT,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
    ReceiptPubkey,
)
from app.security import RATE_LIMIT_RECEIPT_LOOKUP, limit_by_ip
from app.x402_v2 import canonical_json, decode_header_json, encode_canonical_header

logger = logging.getLogger(__name__)

RECEIPT_SCHEME: Final = "kasgate-receipt-v1"
RECEIPT_TAG: Final = "KasGate-Receipt-v1"
RECEIPT_TTL_SECONDS: Final = 8 * 24 * 3600
PREPAID_TXID_PREFIX: Final = "prepaid:"
_HEADER_MAX_BYTES: Final = 64 * 1024
_TXID_RE: Final = re.compile(r"^(?:[0-9a-f]{64}|prepaid:[0-9a-f-]{36})$")
_CHANNEL_RECEIPT_ID_RE: Final = re.compile(r"^channel:[0-9a-f]{64}:[1-9][0-9]{0,18}$")
_HEX64: Final = re.compile(r"^[0-9a-f]{64}$")


class ReceiptCommon(BaseModel):
    """Fields shared by every kasgate-receipt-v1 shape (everything except payment identifiers)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    endpoint_slug: str
    key_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_status: int
    scheme: str = RECEIPT_SCHEME
    settled_at: str


class ReceiptFields(ReceiptCommon):
    """The signed fields of an on-chain or prepaid kasgate-receipt-v1 (everything except `gateway_signature`)."""

    txid: str


class ChannelReceiptFields(ReceiptCommon):
    """The signed fields of a channel-paid kasgate-receipt-v1. No `txid`; `payment_kind` is the discriminator."""

    channel_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    payment_kind: Literal["channel"] = "channel"
    sequence: int = Field(ge=1)
    settled_sompi: int = Field(ge=1)


def receipt_lookup_id(receipt: dict[str, Any]) -> str:
    """Redis / GET id: `txid` (or `prepaid:<debitId>`) for Phase 1 receipts; `channel:<id>:<seq>` for channel-paid."""
    if receipt.get("payment_kind") == "channel":
        return f"channel:{receipt['channel_id']}:{receipt['sequence']}"
    return str(receipt["txid"])


def receipt_redis_key(lookup_id: str) -> str:
    return f"kasgate:receipt:{lookup_id}"


def settled_at_now() -> str:
    """RFC 3339 UTC with milliseconds and a literal `Z`."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def request_fingerprint(method: str, target: str, body_sha256_hex: str) -> str:
    """SHA-256 of `METHOD\\ntarget\\nsha256(raw_body)`; target is the raw path + query as received."""
    return hashlib.sha256(f"{method.upper()}\n{target}\n{body_sha256_hex}".encode()).hexdigest()


def receipt_digest(fields: dict[str, Any]) -> bytes:
    """The 32-byte digest that is signed: tagged hash `KasGate-Receipt-v1` over the JCS bytes."""
    return tagged_hash(RECEIPT_TAG, canonical_json(fields).encode("utf-8"))


def signing_secret(settings: Settings) -> bytes | None:
    key = settings.receipt_signing_key
    return None if key is None else bytes.fromhex(key.get_secret_value())


def current_key_id(settings: Settings) -> str | None:
    secret = signing_secret(settings)
    return None if secret is None else public_key_from_secret(secret).hex()


def _sign_fields(secret: bytes, fields: dict[str, Any]) -> dict[str, Any]:
    """Attach `gateway_signature` over the JCS of `fields`. Shared by every receipt shape."""
    signature = sign_schnorr(receipt_digest(fields), secret, os.urandom(32))
    return {**fields, "gateway_signature": signature.hex()}


def sign_receipt(
    settings: Settings,
    *,
    endpoint_slug: str,
    request_sha256: str,
    response_sha256: str,
    response_status: int,
    txid: str,
    settled_at: str | None = None,
) -> dict[str, Any] | None:
    """The signed on-chain or prepaid receipt object, or None when no RECEIPT_SIGNING_KEY is configured."""
    secret = signing_secret(settings)
    if secret is None:
        return None
    fields = ReceiptFields(
        endpoint_slug=endpoint_slug,
        key_id=public_key_from_secret(secret).hex(),
        request_sha256=request_sha256,
        response_sha256=response_sha256,
        response_status=response_status,
        settled_at=settled_at or settled_at_now(),
        txid=txid,
    ).model_dump(mode="json")
    return _sign_fields(secret, fields)


def sign_channel_receipt(
    settings: Settings,
    *,
    endpoint_slug: str,
    request_sha256: str,
    response_sha256: str,
    response_status: int,
    channel_id: str,
    sequence: int,
    settled_sompi: int,
    settled_at: str | None = None,
) -> dict[str, Any] | None:
    """The signed channel-paid receipt object, or None when no RECEIPT_SIGNING_KEY is configured."""
    secret = signing_secret(settings)
    if secret is None:
        return None
    fields = ChannelReceiptFields(
        endpoint_slug=endpoint_slug,
        key_id=public_key_from_secret(secret).hex(),
        request_sha256=request_sha256,
        response_sha256=response_sha256,
        response_status=response_status,
        settled_at=settled_at or settled_at_now(),
        channel_id=channel_id,
        sequence=sequence,
        settled_sompi=settled_sompi,
    ).model_dump(mode="json")
    return _sign_fields(secret, fields)


def published_keys(settings: Settings) -> tuple[str | None, list[ReceiptPubkey] | None]:
    """`receipt_signing_pubkey` and `receipt_signing_pubkeys` for the catalog; both None without a key."""
    current = current_key_id(settings)
    if current is None:
        return None, None
    now = datetime.now(UTC)
    keys = [ReceiptPubkey(key_id=current, pubkey=current, valid_from=_iso(settings.receipt_signing_key_valid_from))]
    for old in settings.receipt_previous_keys:
        if old.valid_until > now and old.pubkey != current:
            keys.append(
                ReceiptPubkey(
                    key_id=old.pubkey,
                    pubkey=old.pubkey,
                    valid_from=_iso(old.valid_from),
                    valid_until=_iso(old.valid_until),
                )
            )
    return current, keys


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def receipt_header(receipt: dict[str, Any]) -> str:
    return encode_canonical_header(receipt)


async def store_receipt(redis: Redis, receipt: dict[str, Any]) -> None:
    lookup_id = receipt_lookup_id(receipt)
    try:
        stored = await redis.set(receipt_redis_key(lookup_id), canonical_json(receipt), ex=RECEIPT_TTL_SECONDS, nx=True)
        if not stored:
            logger.warning("receipt for %s already stored; keeping the original", lookup_id)
    except RedisError:
        logger.warning("could not store receipt for %s; the header copy is still valid", lookup_id)


def _settled_txid(response: Response) -> str | None:
    """The receipt `txid` of a settled response, from its PAYMENT-RESPONSE or X-KasGate-Prepaid-Receipt header."""
    prepaid = response.headers.get(HEADER_PREPAID_RECEIPT)
    if prepaid is not None:
        value = _decode(prepaid)
        debit_id = None if value is None else value.get("debitId")
        return f"{PREPAID_TXID_PREFIX}{debit_id}" if isinstance(debit_id, str) else None
    header = response.headers.get(HEADER_PAYMENT_RESPONSE)
    value = None if header is None else _decode(header)
    if value is None:
        return None
    txid = value.get("transaction", value.get("txId"))
    return txid if isinstance(txid, str) and _HEX64.fullmatch(txid) else None


def _decode(header: str) -> dict[str, Any] | None:
    try:
        value = decode_header_json(header, _HEADER_MAX_BYTES)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _inject(response: Response, receipt: dict[str, Any]) -> None:
    """Nest the receipt: `extensions.kasgate.receipt` in PAYMENT-RESPONSE, `receipt` in the prepaid receipt."""
    prepaid = response.headers.get(HEADER_PREPAID_RECEIPT)
    if prepaid is not None:
        value = _decode(prepaid)
        if value is not None:
            value["receipt"] = receipt
            response.headers[HEADER_PREPAID_RECEIPT] = encode_canonical_header(value)
        return
    header = response.headers.get(HEADER_PAYMENT_RESPONSE)
    value = None if header is None else _decode(header)
    if value is None:
        return
    extensions = value.setdefault("extensions", {})
    extensions.setdefault("kasgate", {})["receipt"] = receipt
    response.headers[HEADER_PAYMENT_RESPONSE] = encode_canonical_header(value)


class ReceiptStreamingResponse(StreamingResponse):
    """Streams the body unchanged, hashes it incrementally and ends with the `X-KasGate-Receipt` trailer.

    The opening headers carry no body hash. If the stream aborts, no trailer is sent and nothing is stored.
    Channel-paid streams pass `channel_id` / `sequence` / `settled_sompi` instead of `txid`. When
    `protect_response` is true, a failed sign or store is logged and the already-sent body is left as-is.
    """

    def __init__(
        self,
        source: StreamingResponse,
        settings: Settings,
        redis: Redis,
        *,
        endpoint_slug: str,
        request_sha256: str,
        txid: str | None = None,
        channel_id: str | None = None,
        sequence: int | None = None,
        settled_sompi: int | None = None,
        protect_response: bool = False,
    ) -> None:
        super().__init__(source.body_iterator, status_code=source.status_code)
        planted = HEADER_RECEIPT.lower().encode("latin-1")
        self.raw_headers = [(name, value) for name, value in source.raw_headers if name.lower() != planted]
        self.headers["Trailer"] = HEADER_RECEIPT
        self._settings = settings
        self._redis = redis
        self._slug = endpoint_slug
        self._request_sha256 = request_sha256
        self._txid = txid
        self._channel_id = channel_id
        self._sequence = sequence
        self._settled_sompi = settled_sompi
        self._protect_response = protect_response

    def _sign(self, response_sha256: str) -> dict[str, Any] | None:
        if self._channel_id is not None and self._sequence is not None and self._settled_sompi is not None:
            return sign_channel_receipt(
                self._settings,
                endpoint_slug=self._slug,
                request_sha256=self._request_sha256,
                response_sha256=response_sha256,
                response_status=self.status_code,
                channel_id=self._channel_id,
                sequence=self._sequence,
                settled_sompi=self._settled_sompi,
            )
        if self._txid is None:
            raise ValueError("receipt stream is missing a payment identifier")
        return sign_receipt(
            self._settings,
            endpoint_slug=self._slug,
            request_sha256=self._request_sha256,
            response_sha256=response_sha256,
            response_status=self.status_code,
            txid=self._txid,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        supports_trailers = "http.response.trailers" in scope.get("extensions", {})
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
                "trailers": supports_trailers,
            }
        )
        digest = hashlib.sha256()
        async for chunk in self.body_iterator:
            data = chunk if isinstance(chunk, bytes) else str(chunk).encode(self.charset)
            digest.update(data)
            await send({"type": "http.response.body", "body": data, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        try:
            receipt = self._sign(digest.hexdigest())
            if receipt is None:
                return
            await store_receipt(self._redis, receipt)
        except Exception:
            if not self._protect_response:
                raise
            logger.exception("channel receipt sign or store failed after a complete stream; body already sent")
            return
        if supports_trailers:
            await send(
                {
                    "type": "http.response.trailers",
                    "headers": [(HEADER_RECEIPT.lower().encode(), receipt_header(receipt).encode("ascii"))],
                    "more_trailers": False,
                }
            )


async def finalize_settled_response(response: Response, request: Request, redis: Redis, endpoint_slug: str) -> Response:
    """Attach the response hash and the signed receipt to a settled (paid or prepaid) /p/{slug} response.

    Never touches a 402 or a response without a settlement header (trial, 4xx before payment). Buffered bodies get
    `X-KasGate-Response-Hash` (when enabled, any status) and the receipt inside the settlement header; streamed
    bodies get the trailer instead. Channel-paid calls (a committed voucher recorded on `request.state`) go to
    `finalize_channel_response` so the route-level hook does not strip `X-KasGate-Receipt`.
    """
    channel = getattr(request.state, "channel_receipt", None)
    if isinstance(channel, dict) and "channel_id" in channel and "sequence" in channel and "settled_sompi" in channel:
        try:
            return await finalize_channel_response(
                response,
                request,
                redis,
                endpoint_slug,
                channel_id=str(channel["channel_id"]),
                sequence=int(channel["sequence"]),
                settled_sompi=int(channel["settled_sompi"]),
            )
        except Exception:
            logger.exception(
                "channel receipt failed for %s seq %s; voucher stays committed",
                channel.get("channel_id"),
                channel.get("sequence"),
            )
            return response
    if HEADER_RECEIPT in response.headers:
        del response.headers[HEADER_RECEIPT]
    if response.status_code == 402:
        return response
    txid = _settled_txid(response)
    if txid is None:
        return response
    settings = get_settings()
    fingerprint = _request_sha256(request)
    if isinstance(response, StreamingResponse):
        if signing_secret(settings) is None or fingerprint is None:
            return response
        return ReceiptStreamingResponse(
            response, settings, redis, endpoint_slug=endpoint_slug, request_sha256=fingerprint, txid=txid
        )
    body = bytes(response.body)
    body_hash = hashlib.sha256(body).hexdigest()
    if settings.response_hash_enabled:
        response.headers[HEADER_RESPONSE_HASH] = body_hash
    if fingerprint is None:
        return response
    receipt = sign_receipt(
        settings,
        endpoint_slug=endpoint_slug,
        request_sha256=fingerprint,
        response_sha256=body_hash,
        response_status=response.status_code,
        txid=txid,
    )
    if receipt is None:
        return response
    _inject(response, receipt)
    await store_receipt(redis, receipt)
    return response


async def finalize_channel_response(
    response: Response,
    request: Request,
    redis: Redis,
    endpoint_slug: str,
    *,
    channel_id: str,
    sequence: int,
    settled_sompi: int,
) -> Response:
    """Attach the response hash and a channel-paid receipt to a committed-voucher /p/{slug} response.

    Never issues a receipt on a 402 or an incomplete stream. A failed sign, a missing key, or a Redis
    failure is logged and the paid response (status and body) is returned unchanged otherwise. On-chain
    and prepaid placement is not used: buffered bodies carry `X-KasGate-Receipt`.
    """
    if HEADER_RECEIPT in response.headers:
        del response.headers[HEADER_RECEIPT]
    if response.status_code == 402:
        return response
    settings = get_settings()
    fingerprint = _request_sha256(request)
    if isinstance(response, StreamingResponse):
        if signing_secret(settings) is None or fingerprint is None:
            return response
        return ReceiptStreamingResponse(
            response,
            settings,
            redis,
            endpoint_slug=endpoint_slug,
            request_sha256=fingerprint,
            channel_id=channel_id,
            sequence=sequence,
            settled_sompi=settled_sompi,
            protect_response=True,
        )
    body = bytes(response.body)
    body_hash = hashlib.sha256(body).hexdigest()
    if settings.response_hash_enabled:
        response.headers[HEADER_RESPONSE_HASH] = body_hash
    if fingerprint is None:
        return response
    try:
        receipt = sign_channel_receipt(
            settings,
            endpoint_slug=endpoint_slug,
            request_sha256=fingerprint,
            response_sha256=body_hash,
            response_status=response.status_code,
            channel_id=channel_id,
            sequence=sequence,
            settled_sompi=settled_sompi,
        )
    except Exception:
        logger.exception(
            "channel receipt sign failed for %s seq %s; voucher stays committed",
            channel_id,
            sequence,
        )
        return response
    if receipt is None:
        return response
    response.headers[HEADER_RECEIPT] = receipt_header(receipt)
    try:
        await store_receipt(redis, receipt)
    except Exception:
        logger.exception(
            "channel receipt store failed for %s seq %s; the header copy is still valid",
            channel_id,
            sequence,
        )
    return response


def _request_sha256(request: Request) -> str | None:
    body_hash = getattr(request.state, "body_sha256", None)
    if not isinstance(body_hash, str):
        body_hash = hashlib.sha256(b"").hexdigest()
    scope: MutableMapping[str, Any] = request.scope
    raw_path = scope.get("raw_path")
    path = raw_path.decode("latin-1").split("?", 1)[0] if isinstance(raw_path, bytes) else request.url.path
    query = scope.get("query_string", b"")
    query_text = query.decode("latin-1") if isinstance(query, bytes) else ""
    target = path + (f"?{query_text}" if query_text else "")
    return request_fingerprint(request.method, target, body_hash)


router = APIRouter(prefix="/v1", tags=["public"])


@router.get(
    "/receipts/{txid:path}", include_in_schema=True, dependencies=[Depends(limit_by_ip(RATE_LIMIT_RECEIPT_LOOKUP))]
)
async def get_receipt(txid: str, redis: Annotated[Redis, Depends(get_redis)]) -> Response:
    """The stored signed receipt for a settled txid, `prepaid:<debitId>`, or `channel:<id>:<seq>`.

    Public by capability-id. Malformed or unknown ids are 404 `receipt_not_found` (never 400).
    """
    not_found = JSONResponse(status_code=404, content={"error": "receipt_not_found"})
    if not _TXID_RE.fullmatch(txid) and not _CHANNEL_RECEIPT_ID_RE.fullmatch(txid):
        return not_found
    try:
        stored = await redis.get(receipt_redis_key(txid))
    except RedisError:
        return JSONResponse(status_code=503, content={"error": "service_unavailable"})
    if stored is None:
        return not_found
    text = stored.decode("utf-8") if isinstance(stored, bytes) else str(stored)
    return Response(content=text, media_type="application/json", headers={"Cache-Control": "public, max-age=60"})
