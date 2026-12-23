"""GateKeeper MPP (method="kaspa") rail (IETF draft-httpauth-payment-01).

Additive HTTP 402 payment rail alongside x402, k402, and KasGate prepaid headers:
- Challenge:  WWW-Authenticate: Payment id="...", realm="...", method="kaspa", intent="charge|session", ...
- Credential: Authorization: Payment <base64url-nopad JSON>
- Receipt:    Payment-Receipt: <base64url-nopad JCS JSON>
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from fastapi import Request
from kaspa import Transaction
from pydantic import BaseModel, ConfigDict, Field, field_validator
from redis.asyncio import Redis

from app.config import get_settings
from app.kaspa_types import TX_ID_RE, validate_kaspa_address, validate_tx_id
from app.models import Endpoint
from app.schemas import (
    MAX_RAW_TX_CHARS,
    NONCE_RE,
    K402UtxoOffer,
    PaymentRequired,
    new_payment_nonce,
    normalise_signature,
)

HEADER_WWW_AUTHENTICATE: Final[str] = "WWW-Authenticate"
HEADER_AUTHORIZATION: Final[str] = "Authorization"
HEADER_PAYMENT_RECEIPT: Final[str] = "Payment-Receipt"

MPP_SCHEME: Final[str] = "Payment"
MPP_METHOD_KASPA: Final[str] = "kaspa"
MPP_INTENT_CHARGE: Final[str] = "charge"
MPP_INTENT_SESSION: Final[str] = "session"
MPP_SESSION_TYPE_PREPAID: Final[str] = "kasgate-prepaid"
MPP_MAX_HEADER_BYTES: Final[int] = 64 * 1024
MPP_CHALLENGE_KEY_PREFIX: Final[str] = "kasgate:mpp:challenge:"

_UNSAFE_AUTH_PARAM_RE: Final[re.Pattern[str]] = re.compile(r'[\x00-\x1f\x7f"\\]')
_B64URL_NOPAD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]+$")
_TX_ID_HEX_RE: Final[re.Pattern[str]] = re.compile(TX_ID_RE)


class MppParseError(ValueError):
    """Raised when an Authorization: Payment header cannot be parsed or fails basic schema validation."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def mpp_challenge_key(challenge_id: str) -> str:
    return f"{MPP_CHALLENGE_KEY_PREFIX}{challenge_id}"


def new_mpp_challenge_id() -> str:
    return f"mpp_{secrets.token_hex(16)}"


def sanitize_auth_param(value: str) -> str:
    """Strip CR, LF, quotes, backslashes, and ASCII control characters from an HTTP auth-param value."""
    return _UNSAFE_AUTH_PARAM_RE.sub("", value)


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic JSON encoding (sorted keys, no whitespace, UTF-8)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def b64url_encode(data: bytes) -> str:
    """RFC 4648 base64url encoding without '=' padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode_strict(token: str, *, max_bytes: int = MPP_MAX_HEADER_BYTES) -> bytes:
    """Strict RFC 4648 base64url-nopad decoder rejecting whitespace, padding, invalid chars, and non-canonical bits."""
    if not token or len(token) > max_bytes:
        raise ValueError("base64url token is empty or exceeds size limit")
    if _B64URL_NOPAD_RE.fullmatch(token) is None:
        raise ValueError("base64url token contains invalid characters")
    if len(token) % 4 == 1:
        raise ValueError("base64url token has invalid length")
    padded = token + "=" * ((-len(token)) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except ValueError as exc:
        raise ValueError("base64url decoding failed") from exc
    if len(raw) > max_bytes:
        raise ValueError("decoded base64url payload exceeds size limit")
    if b64url_encode(raw) != token:
        raise ValueError("base64url token is not canonically encoded")
    return raw


def compute_body_digest(body: bytes) -> str | None:
    """RFC 9530 SHA-256 Content-Digest token for a non-empty body, or None for an empty body."""
    if not body:
        return None
    digest_b64 = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
    return f"sha-256=:{digest_b64}:"


def format_rfc3339_utc(dt: datetime) -> str:
    """Format a datetime as UTC RFC 3339 with 'Z' suffix and whole-second precision."""
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def public_origin(request: Request | None = None) -> str:
    """Public scheme + host origin of this gateway."""
    configured = get_settings().public_base_url.strip().rstrip("/")
    if configured:
        return configured
    if request is not None and request.url.netloc:
        return f"{request.url.scheme}://{request.url.netloc}"
    return "https://kasgate.app"


def gateway_realm(request: Request | None = None) -> str:
    """Gateway host realm used in WWW-Authenticate: Payment."""
    origin = public_origin(request)
    parsed = urlsplit(origin)
    host = parsed.netloc or parsed.path or "kasgate.app"
    cleaned = sanitize_auth_param(host)
    return cleaned or "kasgate.app"


def is_mpp_authorization_header(value: str | None) -> bool:
    """Return True only for Authorization: Payment <...> (case-insensitive scheme per RFC 9110)."""
    if not value:
        return False
    stripped = value.lstrip(" \t")
    return len(stripped) >= 8 and stripped[:7].lower() == "payment" and stripped[7] in (" ", "\t")


def format_www_authenticate_header(
    *,
    challenge_id: str,
    realm: str,
    intent: str,
    expires: str,
    request_b64: str,
    digest: str | None = None,
) -> str:
    """Format a sanitized WWW-Authenticate: Payment header."""
    parts = [
        f'id="{sanitize_auth_param(challenge_id)}"',
        f'realm="{sanitize_auth_param(realm)}"',
        f'method="{MPP_METHOD_KASPA}"',
        f'intent="{sanitize_auth_param(intent)}"',
        f'expires="{sanitize_auth_param(expires)}"',
        f'request="{sanitize_auth_param(request_b64)}"',
    ]
    if digest is not None:
        parts.append(f'digest="{sanitize_auth_param(digest)}"')
    return f"{MPP_SCHEME} " + ", ".join(parts)


# ---------------------------------------------------------------- Pydantic schemas


class MppChallengeEcho(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=128)
    realm: str = Field(min_length=1, max_length=255)
    method: str = Field(min_length=1, max_length=64)
    intent: str = Field(min_length=1, max_length=64)
    request: str = Field(min_length=1, max_length=16384)
    expires: str | None = Field(default=None, max_length=64)
    digest: str | None = Field(default=None, max_length=128)


class MppTxidPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["txid"]
    txid: str = Field(min_length=64, max_length=64)

    @field_validator("txid")
    @classmethod
    def _validate_txid(cls, value: str) -> str:
        return validate_tx_id(value)


class MppRawTxPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["rawTx"]
    rawTx: str = Field(min_length=2, max_length=MAX_RAW_TX_CHARS)
    payerAddress: str = Field(min_length=10, max_length=128)
    payerSignature: str = Field(pattern=r"^[0-9a-fA-F]{128}$")
    txId: str | None = Field(default=None, min_length=64, max_length=64)

    @field_validator("payerSignature", mode="before")
    @classmethod
    def _norm_sig(cls, value: object) -> object:
        return normalise_signature(value)

    @field_validator("payerAddress")
    @classmethod
    def _validate_addr(cls, value: str) -> str:
        return validate_kaspa_address(value)

    @field_validator("txId")
    @classmethod
    def _validate_txid(cls, value: str | None) -> str | None:
        return None if value is None else validate_tx_id(value)


class MppPrepaidPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["prepaid"]
    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    signature: str = Field(pattern=r"^[0-9a-fA-F]{128}$")
    payerAddress: str | None = Field(default=None, max_length=128)

    @field_validator("signature", mode="before")
    @classmethod
    def _norm_sig(cls, value: object) -> object:
        return normalise_signature(value)


MppPayload = Annotated[
    MppTxidPayload | MppRawTxPayload | MppPrepaidPayload,
    Field(discriminator="type"),
]


class MppCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    challenge: MppChallengeEcho
    payload: MppPayload
    source: str | None = Field(default=None, max_length=512)


# ---------------------------------------------------------------- Redis challenge record


@dataclass(frozen=True)
class StoredMppChallenge:
    challenge_id: str
    endpoint_id: str
    slug: str
    realm: str
    method: str
    intent: str
    request_b64: str
    expires: str
    expires_at_ts: int
    digest: str | None
    network: str
    amount_sompi: str
    recipient: str
    v1_nonce: str | None = None
    k402_payment_id: str | None = None
    session_nonce: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "challenge_id": self.challenge_id,
                "endpoint_id": self.endpoint_id,
                "slug": self.slug,
                "realm": self.realm,
                "method": self.method,
                "intent": self.intent,
                "request_b64": self.request_b64,
                "expires": self.expires,
                "expires_at_ts": self.expires_at_ts,
                "digest": self.digest,
                "network": self.network,
                "amount_sompi": self.amount_sompi,
                "recipient": self.recipient,
                "v1_nonce": self.v1_nonce,
                "k402_payment_id": self.k402_payment_id,
                "session_nonce": self.session_nonce,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> StoredMppChallenge | None:
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                challenge_id=str(data["challenge_id"]),
                endpoint_id=str(data["endpoint_id"]),
                slug=str(data["slug"]),
                realm=str(data["realm"]),
                method=str(data["method"]),
                intent=str(data["intent"]),
                request_b64=str(data["request_b64"]),
                expires=str(data["expires"]),
                expires_at_ts=int(data["expires_at_ts"]),
                digest=None if data.get("digest") is None else str(data["digest"]),
                network=str(data["network"]),
                amount_sompi=str(data["amount_sompi"]),
                recipient=str(data["recipient"]),
                v1_nonce=None if data.get("v1_nonce") is None else str(data["v1_nonce"]),
                k402_payment_id=None if data.get("k402_payment_id") is None else str(data["k402_payment_id"]),
                session_nonce=None if data.get("session_nonce") is None else str(data["session_nonce"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class MppChargeQuote:
    """The exact outputs a buyer was told to pay by an issued intent="charge" challenge."""

    merchant_address: str
    merchant_amount_sompi: int
    fee_address: str | None
    fee_amount_sompi: int
    memo: str


_SOMPI_DECIMAL_RE = re.compile(r"(?:0|[1-9][0-9]{0,19})")


def quoted_charge_terms(stored: StoredMppChallenge) -> MppChargeQuote | None:
    """The untagged merchant and fee outputs quoted in the stored challenge canonical request.

    The MPP charge quotes the v1 challenge split (merchantAmountSompi / feeAmountSompi), never the k402
    offer random sompi tag. The stored request is exactly what the client echoed and what the binding
    check matched, so it is the authoritative quote. Returns None when the stored request is unreadable.
    """
    try:
        data = json.loads(b64url_decode_strict(stored.request_b64))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("methodDetails"), dict):
        return None
    details = data["methodDetails"]
    merchant = details.get("merchantAddress")
    merchant_amount = details.get("merchantAmountSompi")
    fee_amount = details.get("feeAmountSompi")
    fee_address = details.get("feeAddress")
    memo = details.get("memo")
    # The memo binds the paying transaction to this one challenge through its kasgate:v1:<memo> payload.
    if not isinstance(memo, str) or not memo or memo != stored.v1_nonce:
        return None
    if not isinstance(merchant, str) or not merchant:
        return None
    if not isinstance(merchant_amount, str) or _SOMPI_DECIMAL_RE.fullmatch(merchant_amount) is None:
        return None
    if not isinstance(fee_amount, str) or _SOMPI_DECIMAL_RE.fullmatch(fee_amount) is None:
        return None
    if fee_address is not None and (not isinstance(fee_address, str) or not fee_address):
        return None
    total = data.get("amount")
    if not isinstance(total, str) or _SOMPI_DECIMAL_RE.fullmatch(total) is None:
        return None
    if int(merchant_amount) + int(fee_amount) != int(total) or total != stored.amount_sompi:
        return None
    if merchant != stored.recipient:
        return None
    return MppChargeQuote(
        merchant_address=merchant,
        merchant_amount_sompi=int(merchant_amount),
        fee_address=fee_address,
        fee_amount_sompi=int(fee_amount),
        memo=memo,
    )


@dataclass(frozen=True)
class MppRequestContext:
    """Attached to request.state when a request is authenticated via Authorization: Payment."""

    intent: str
    challenge_id: str
    network: str


# ---------------------------------------------------------------- Challenge issuance


async def issue_mpp_charge_header(
    redis: Redis,
    request: Request,
    endpoint: Endpoint,
    required: PaymentRequired,
    offer: K402UtxoOffer,
    body: bytes,
) -> str:
    """Issue and persist an MPP intent="charge" challenge bound to the endpoint and underlying v1/k402 offers."""
    settings = get_settings()
    challenge_id = new_mpp_challenge_id()
    realm = gateway_realm(request)
    expires_dt = required.expiresAt.astimezone(UTC).replace(microsecond=0)
    expires = format_rfc3339_utc(expires_dt)
    digest = compute_body_digest(body)

    method_details: dict[str, Any] = {
        "network": str(required.network),
        "paymentId": required.nonce,
        "merchantAddress": required.payTo,
        "merchantAmountSompi": str(required.merchant_amount_sompi),
        "feeAmountSompi": str(required.fee_amount_sompi),
        "memo": required.nonce,
    }
    if required.fee_amount_sompi > 0 and required.platformFee.feeTo:
        method_details["feeAddress"] = required.platformFee.feeTo

    request_obj: dict[str, Any] = {
        "amount": str(required.amount),
        "currency": "KAS",
        "recipient": required.payTo,
        "methodDetails": method_details,
    }
    request_b64 = b64url_encode(canonical_json_bytes(request_obj))

    stored = StoredMppChallenge(
        challenge_id=challenge_id,
        endpoint_id=str(endpoint.id),
        slug=endpoint.slug,
        realm=realm,
        method=MPP_METHOD_KASPA,
        intent=MPP_INTENT_CHARGE,
        request_b64=request_b64,
        expires=expires,
        expires_at_ts=int(expires_dt.timestamp()),
        digest=digest,
        network=str(required.network),
        amount_sompi=str(required.amount),
        recipient=required.payTo,
        v1_nonce=required.nonce,
        k402_payment_id=offer.payment_id,
    )
    await redis.set(mpp_challenge_key(challenge_id), stored.to_json(), ex=settings.payment_max_age_seconds)
    return format_www_authenticate_header(
        challenge_id=challenge_id,
        realm=realm,
        intent=MPP_INTENT_CHARGE,
        expires=expires,
        request_b64=request_b64,
        digest=digest,
    )


async def issue_mpp_session_header(
    redis: Redis,
    request: Request,
    endpoint: Endpoint,
    merchant_address: str,
    amount_sompi: int,
    body: bytes,
) -> str:
    """Issue and persist an MPP intent="session" challenge for GateKeeper prepaid sessions."""
    settings = get_settings()
    challenge_id = new_mpp_challenge_id()
    realm = gateway_realm(request)
    expires_dt = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=settings.payment_max_age_seconds)
    expires = format_rfc3339_utc(expires_dt)
    digest = compute_body_digest(body)
    session_nonce = new_payment_nonce()
    origin = public_origin(request)

    request_obj: dict[str, Any] = {
        "amount": str(amount_sompi),
        "currency": "KAS",
        "recipient": merchant_address,
        "methodDetails": {
            "network": str(settings.kaspa_network),
            "sessionType": MPP_SESSION_TYPE_PREPAID,
            "nonce": session_nonce,
            "depositUrl": f"{origin}/v1/prepaid/deposits",
        },
    }
    request_b64 = b64url_encode(canonical_json_bytes(request_obj))

    stored = StoredMppChallenge(
        challenge_id=challenge_id,
        endpoint_id=str(endpoint.id),
        slug=endpoint.slug,
        realm=realm,
        method=MPP_METHOD_KASPA,
        intent=MPP_INTENT_SESSION,
        request_b64=request_b64,
        expires=expires,
        expires_at_ts=int(expires_dt.timestamp()),
        digest=digest,
        network=str(settings.kaspa_network),
        amount_sompi=str(amount_sompi),
        recipient=merchant_address,
        session_nonce=session_nonce,
    )
    await redis.set(mpp_challenge_key(challenge_id), stored.to_json(), ex=settings.payment_max_age_seconds)
    return format_www_authenticate_header(
        challenge_id=challenge_id,
        realm=realm,
        intent=MPP_INTENT_SESSION,
        expires=expires,
        request_b64=request_b64,
        digest=digest,
    )


async def load_mpp_challenge(redis: Redis, challenge_id: str) -> StoredMppChallenge | None:
    raw = await redis.get(mpp_challenge_key(challenge_id))
    if raw is None:
        return None
    return StoredMppChallenge.from_json(raw)


async def consume_mpp_challenge(redis: Redis, challenge_id: str) -> None:
    await redis.delete(mpp_challenge_key(challenge_id))


# ---------------------------------------------------------------- Credential parsing & verification


def parse_mpp_authorization(header_value: str) -> MppCredential:
    """Parse and strictly validate Authorization: Payment <base64url-nopad JSON>."""
    if len(header_value.encode("utf-8")) > MPP_MAX_HEADER_BYTES:
        raise MppParseError(400, "invalid_payment_header", "Authorization: Payment header exceeds 64 KB limit")
    stripped = header_value.lstrip(" \t")
    if not is_mpp_authorization_header(stripped):
        raise MppParseError(402, "invalid_payment_header", "Authorization header does not use Payment scheme")
    token = stripped[7:].strip(" \t")
    if not token or any(ch in token for ch in (" ", "\t", "\r", "\n")):
        raise MppParseError(402, "invalid_payment_header", "Authorization: Payment credential token is malformed")
    try:
        raw_bytes = b64url_decode_strict(token, max_bytes=MPP_MAX_HEADER_BYTES)
    except ValueError as exc:
        raise MppParseError(
            402, "invalid_payment_header", f"Authorization: Payment base64url is invalid: {exc}"
        ) from exc
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise MppParseError(
            402, "invalid_payment_header", "Authorization: Payment credential is not valid JSON"
        ) from exc
    if not isinstance(data, dict):
        raise MppParseError(402, "invalid_payment_header", "Authorization: Payment credential must be a JSON object")
    try:
        return MppCredential.model_validate(data)
    except Exception as exc:
        raise MppParseError(402, "invalid_payment_header", f"Authorization: Payment schema is invalid: {exc}") from exc


def resolve_raw_tx_id(payload: MppRawTxPayload) -> str:
    """Resolve the 64-hex transaction id for a rawTx payload (explicit txId, JSON 'id', or Transaction.finalize())."""
    if payload.txId is not None:
        return payload.txId
    try:
        parsed = json.loads(payload.rawTx)
    except (ValueError, RecursionError) as exc:
        raise MppParseError(402, "invalid_payment_header", "rawTx payload is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise MppParseError(402, "invalid_payment_header", "rawTx payload must be a JSON object")
    embedded_id = parsed.get("id")
    if isinstance(embedded_id, str) and _TX_ID_HEX_RE.fullmatch(embedded_id.strip().lower()):
        return embedded_id.strip().lower()
    try:
        tx = Transaction.from_dict(parsed)
        tx.finalize()
        return validate_tx_id(str(tx.id))
    except Exception as exc:
        raise MppParseError(402, "invalid_payment_header", "could not determine txId from rawTx") from exc


def verify_mpp_challenge_binding(
    credential: MppCredential,
    stored: StoredMppChallenge | None,
    *,
    endpoint_id: uuid.UUID,
    expected_realm: str,
    body: bytes,
) -> tuple[str, str] | None:
    """Verify strict constant-time challenge binding. Returns (error_code, message) on failure, or None on success."""
    ch = credential.challenge
    if not hmac.compare_digest(ch.method, MPP_METHOD_KASPA):
        return ("invalid_payment_header", "unsupported MPP payment method")
    if ch.intent not in (MPP_INTENT_CHARGE, MPP_INTENT_SESSION):
        return ("invalid_payment_header", "unsupported MPP payment intent")
    if not hmac.compare_digest(ch.realm, expected_realm):
        return ("invalid_payment_header", "MPP challenge realm mismatch")
    if stored is None:
        return ("payment_expired", "MPP challenge is unknown or has expired")
    if stored.expires_at_ts <= int(datetime.now(UTC).timestamp()):
        return ("payment_expired", "MPP challenge has expired")
    if not hmac.compare_digest(stored.challenge_id, ch.id):
        return ("invalid_payment_header", "MPP challenge id mismatch")
    if not hmac.compare_digest(stored.endpoint_id, str(endpoint_id)):
        return ("invalid_payment_header", "MPP challenge was issued for a different endpoint")
    if not hmac.compare_digest(stored.intent, ch.intent):
        return ("invalid_payment_header", "MPP challenge intent mismatch")
    if not hmac.compare_digest(stored.realm, ch.realm):
        return ("invalid_payment_header", "MPP challenge realm mismatch")
    if not hmac.compare_digest(stored.request_b64, ch.request):
        return ("invalid_payment_header", "MPP challenge request binding mismatch")
    if ch.expires is None or not hmac.compare_digest(stored.expires, ch.expires):
        return ("invalid_payment_header", "MPP challenge expires binding mismatch")

    live_digest = compute_body_digest(body)
    if (stored.digest is not None or ch.digest is not None or live_digest is not None) and (
        stored.digest is None
        or ch.digest is None
        or live_digest is None
        or not hmac.compare_digest(stored.digest, ch.digest)
        or not hmac.compare_digest(stored.digest, live_digest)
    ):
        return ("invalid_payment_header", "MPP challenge digest does not match request body")

    if ch.intent == MPP_INTENT_CHARGE and credential.payload.type not in ("txid", "rawTx"):
        return ("invalid_payment_header", "intent='charge' requires payload.type 'txid' or 'rawTx'")
    if ch.intent == MPP_INTENT_SESSION and credential.payload.type != "prepaid":
        return ("invalid_payment_header", "intent='session' requires payload.type 'prepaid'")
    return None


# ---------------------------------------------------------------- Payment-Receipt header


def build_payment_receipt_header(
    *,
    intent: str,
    challenge_id: str,
    reference: str,
    network: str,
    receipt: dict[str, Any] | None,
    request: Request | None = None,
) -> str:
    """Encode the Payment-Receipt header as base64url-nopad canonical JSON."""
    payload: dict[str, Any] = {
        "status": "success",
        "method": MPP_METHOD_KASPA,
        "intent": intent,
        "challengeId": challenge_id,
        "reference": reference,
        "timestamp": format_rfc3339_utc(datetime.now(UTC)),
        "network": network,
        "receipt": receipt,
        "keysUrl": f"{public_origin(request)}/.well-known/kasgate-keys.json",
    }
    return b64url_encode(canonical_json_bytes(payload))
