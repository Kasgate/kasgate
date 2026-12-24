"""kasgate-receipt-v1 / kasgate-receipt-v2: signed delivery attestations (docs/CONTRACTS.md).

A receipt binds one settled payment to the request fingerprint and the exact response body the gateway sent.
On-chain and prepaid receipts bind a `txid`; channel-paid receipts bind `{channel_id, sequence, settled_sompi}`
with `payment_kind: "channel"` and no `txid`. Both are signed with BIP-340 Schnorr over a BIP-340 tagged hash of
the RFC 8785 (JCS) bytes of the canonical object; `gateway_signature` is a sibling field and is not signed.
Receipts are kept in Redis for 8 days (no table, so no migration).

Versions (cross-network replay hardening, Wave 4A):

* `kasgate-receipt-v1` (tag `KasGate-Receipt-v1`) carries no network. It was only ever issued on testnet-10, so a
  v1 receipt is valid ONLY against `kaspa:testnet-10` (`verify_receipt` refuses it for any other network).
* `kasgate-receipt-v2` (tag `KasGate-Receipt-v2`) adds the signed `network` (`kaspa:testnet-10` / `kaspa:mainnet`)
  and, optionally, the signed `gateway_origin` (the `scheme://host[:port]` of `PUBLIC_BASE_URL`). Both shapes
  (`txid` and channel `channel:<id>:<seq>`) have a v2 form. The distinct tag means a v1 signature never verifies as
  v2 (or vice versa).

Which version is signed: `default_receipt_version` — v2 on every network other than testnet-10 (a mainnet gateway
never issues a network-less receipt), v1 on testnet-10 so existing TN10 verifiers (SDKs, the any-language examples,
the Pay UI) keep working unchanged until the cutover. Callers may pass `version=2` explicitly.
"""

import asyncio
import hashlib
import logging
import os
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.types import Receive, Scope, Send

from app.bip340 import public_key_from_secret, sign_schnorr, tagged_hash, verify_schnorr
from app.config import Settings, get_settings
from app.deps import get_redis
from app.private402 import request_target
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
RECEIPT_SCHEME_V2: Final = "kasgate-receipt-v2"
RECEIPT_TAG_V2: Final = "KasGate-Receipt-v2"
NETWORK_TESTNET: Final = "kaspa:testnet-10"
NETWORK_MAINNET: Final = "kaspa:mainnet"
# A v1 receipt has no network field: v1 was only issued on testnet-10, so that is the only network it is valid on.
V1_RECEIPT_NETWORK: Final = NETWORK_TESTNET
ReceiptNetwork = Literal["kaspa:testnet-10", "kaspa:mainnet"]
ReceiptVersion = Literal[1, 2]
_RECEIPT_TAGS: Final[dict[str, str]] = {RECEIPT_SCHEME: RECEIPT_TAG, RECEIPT_SCHEME_V2: RECEIPT_TAG_V2}
_ORIGIN_PATTERN: Final = r"^https?://[a-z0-9.\-]+(?::[0-9]{1,5})?$"
_ORIGIN_RE: Final = re.compile(_ORIGIN_PATTERN)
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
    response_bytes: int | None = Field(default=None, ge=0)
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


class StablecoinSettlementBlock(BaseModel):
    """Wave 4B: the signed stablecoin_settlement block of a kasgate-receipt-v2 Pay settlement receipt (3-hash binding).

    Only ever part of a v2 receipt; v1 receipts and KAS-native v2 receipts never carry it (omitted when absent)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    settlement_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    session_id: str = Field(pattern=r"^pay_[0-9a-f]{32}$")
    rail: Literal["base:usdc", "base:usdt", "bnb:usdt", "solana:usdt", "tron:usdt"]
    provider: Literal["mock", "changenow", "changelly"]
    fee_bearer: Literal["buyer"] = "buyer"
    merchant_payout_usd: str = Field(pattern=r"^(0|[1-9][0-9]*)\.[0-9]{6}$")
    merchant_payout_address: str = Field(min_length=1, max_length=128)
    swap_input_sompi: int = Field(ge=1)
    protocol_fee_sompi: int = Field(ge=0)  # 0 under the KasGate Pay 0% launch tier (no fee output)
    total_buyer_sompi: int = Field(ge=1)
    buyer_kas_txid: str = Field(pattern=r"^[0-9a-f]{64}$")
    swap_order_id: str = Field(min_length=1, max_length=128)
    swap_tx_hash: str | None = Field(default=None, min_length=1, max_length=128)
    merchant_stablecoin_tx_hash: str = Field(min_length=1, max_length=128)


MAINNET_KUSDT_COVENANT_ID: Final = "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3"


class KusdtSettlementBlock(BaseModel):
    """Signed kusdt_settlement block of a kasgate-receipt-v2 Testnet 10 kUSDT (KCC-20) settlement receipt.

    Only ever part of a v2 receipt on kaspa:testnet-10; omitted when absent."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    covenant_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    amount_units: int = Field(ge=1)
    decimals: Literal[6] = 6
    output_index: int = Field(ge=0)
    txid: str = Field(pattern=r"^[0-9a-f]{64}$")
    network: Literal["kaspa:testnet-10"] = "kaspa:testnet-10"

    @field_validator("covenant_id")
    @classmethod
    def _reject_mainnet_covenant(cls, value: str) -> str:
        if value == MAINNET_KUSDT_COVENANT_ID:
            raise ValueError("mainnet kUSDT covenant_id is not allowed")
        return value


class ReceiptFieldsV2(ReceiptFields):
    """kasgate-receipt-v2 on-chain / prepaid fields: v1 plus the signed `network` and optional `gateway_origin`."""

    scheme: Literal["kasgate-receipt-v2"] = "kasgate-receipt-v2"
    network: ReceiptNetwork
    gateway_origin: str | None = Field(default=None, pattern=_ORIGIN_PATTERN, max_length=255)
    # Wave 4B: present only on KasGate Pay stablecoin settlement receipts (omitted, so unsigned-absent, otherwise).
    stablecoin_settlement: StablecoinSettlementBlock | None = None
    # Present only on Testnet 10 kUSDT (KCC-20) direct L1 settlement receipts (omitted when absent).
    kusdt_settlement: KusdtSettlementBlock | None = None


class ChannelReceiptFieldsV2(ChannelReceiptFields):
    """kasgate-receipt-v2 channel-paid fields: v1 channel fields plus `network` and optional `gateway_origin`."""

    scheme: Literal["kasgate-receipt-v2"] = "kasgate-receipt-v2"
    network: ReceiptNetwork
    gateway_origin: str | None = Field(default=None, pattern=_ORIGIN_PATTERN, max_length=255)


class ReceiptVerificationError(ValueError):
    """A receipt failed `verify_receipt` (shape, network/origin binding, key or signature)."""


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


def receipt_tag(scheme: object) -> str:
    """The BIP-340 tag of a receipt scheme (`KasGate-Receipt-v1` or `KasGate-Receipt-v2`)."""
    tag = _RECEIPT_TAGS.get(scheme) if isinstance(scheme, str) else None
    if tag is None:
        raise ReceiptVerificationError(f"unknown receipt scheme {scheme!r}")
    return tag


def receipt_digest(fields: dict[str, Any]) -> bytes:
    """The 32-byte digest that is signed: the tagged hash of the receipt's scheme over the JCS bytes.

    Fields without a `scheme` hash as v1 (backward compatible with every existing caller)."""
    return tagged_hash(receipt_tag(fields.get("scheme", RECEIPT_SCHEME)), canonical_json(fields).encode("utf-8"))


def default_receipt_version(settings: Settings) -> ReceiptVersion:
    """v2 on every network but testnet-10 (never a network-less receipt off TN10); v1 on testnet-10 (compat)."""
    return 1 if settings.kaspa_network == NETWORK_TESTNET else 2


def receipt_gateway_origin(settings: Settings) -> str | None:
    """`scheme://host[:port]` of `PUBLIC_BASE_URL` (lowercase), or None when it is not a plain http(s) origin."""
    parsed = urlsplit(settings.public_base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    origin = f"{parsed.scheme}://{parsed.hostname.lower()}" + (f":{port}" if port is not None else "")
    return origin if _ORIGIN_RE.fullmatch(origin) and len(origin) <= 255 else None


def _versioned_fields(
    settings: Settings,
    version: ReceiptVersion | None,
    v1: ReceiptFields | ChannelReceiptFields,
    *,
    kusdt_settlement: KusdtSettlementBlock | None = None,
) -> dict[str, Any]:
    """The JCS-ready signed fields for `version` (default `default_receipt_version`); v2 adds network + origin."""
    chosen = (2 if kusdt_settlement is not None else default_receipt_version(settings)) if version is None else version
    if chosen == 1:
        if kusdt_settlement is not None:
            raise ValueError("kusdt_settlement requires kasgate-receipt-v2")
        return v1.model_dump(mode="json", exclude_none=True)
    extra: dict[str, Any] = {"network": settings.kaspa_network, "gateway_origin": receipt_gateway_origin(settings)}
    if kusdt_settlement is not None:
        if isinstance(v1, ChannelReceiptFields):
            raise ValueError("kusdt_settlement is not valid on channel receipts")
        if settings.kaspa_network != NETWORK_TESTNET:
            raise ValueError("kusdt_settlement is supported on kaspa:testnet-10 only")
        if kusdt_settlement.txid != v1.txid:
            raise ValueError("kusdt_settlement.txid must match receipt txid")
        extra["kusdt_settlement"] = kusdt_settlement
    base = v1.model_dump(mode="json", exclude={"scheme"}, exclude_none=True)
    model: type[ReceiptFieldsV2] | type[ChannelReceiptFieldsV2] = (
        ChannelReceiptFieldsV2 if isinstance(v1, ChannelReceiptFields) else ReceiptFieldsV2
    )
    return model.model_validate({**base, **extra}).model_dump(mode="json", exclude_none=True)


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
    response_bytes: int | None = None,
    settled_at: str | None = None,
    version: ReceiptVersion | None = None,
    kusdt_settlement: KusdtSettlementBlock | Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The signed on-chain or prepaid receipt object, or None when no RECEIPT_SIGNING_KEY is configured.

    `version` None means `default_receipt_version(settings)` (or v2 when `kusdt_settlement` is provided);
    v2 binds `settings.kaspa_network` (+ origin)."""
    secret = signing_secret(settings)
    if secret is None:
        return None
    kusdt_block = (
        None
        if kusdt_settlement is None
        else (
            kusdt_settlement
            if isinstance(kusdt_settlement, KusdtSettlementBlock)
            else KusdtSettlementBlock.model_validate(kusdt_settlement)
        )
    )
    fields = ReceiptFields(
        endpoint_slug=endpoint_slug,
        key_id=public_key_from_secret(secret).hex(),
        request_sha256=request_sha256,
        response_bytes=response_bytes,
        response_sha256=response_sha256,
        response_status=response_status,
        settled_at=settled_at or settled_at_now(),
        txid=txid,
    )
    return _sign_fields(secret, _versioned_fields(settings, version, fields, kusdt_settlement=kusdt_block))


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
    response_bytes: int | None = None,
    settled_at: str | None = None,
    version: ReceiptVersion | None = None,
) -> dict[str, Any] | None:
    """The signed channel-paid receipt object, or None when no RECEIPT_SIGNING_KEY is configured.

    `version` None means `default_receipt_version(settings)`; v2 binds `settings.kaspa_network` (+ origin)."""
    secret = signing_secret(settings)
    if secret is None:
        return None
    fields = ChannelReceiptFields(
        endpoint_slug=endpoint_slug,
        key_id=public_key_from_secret(secret).hex(),
        request_sha256=request_sha256,
        response_bytes=response_bytes,
        response_sha256=response_sha256,
        response_status=response_status,
        settled_at=settled_at or settled_at_now(),
        channel_id=channel_id,
        sequence=sequence,
        settled_sompi=settled_sompi,
    )
    return _sign_fields(secret, _versioned_fields(settings, version, fields))


def verify_receipt(
    receipt: Mapping[str, Any],
    *,
    pubkeys: str | Iterable[str],
    network: str,
    gateway_origin: str | None = None,
    response_body: bytes | None = None,
) -> dict[str, Any]:
    """Verify a stored or received receipt against the network (and optionally the origin) the verifier expects.

    * v1 (no `network` field): accepted ONLY when `network == "kaspa:testnet-10"`; a v1 object that carries a
      `network` or `gateway_origin` is malformed (those keys would be unsigned).
    * v2: `network` must equal `network`; with `gateway_origin` set the receipt must carry exactly that origin.
    * `key_id` must be one of `pubkeys` and `gateway_signature` must verify under the scheme's tag.

    Returns the receipt (a plain dict) or raises `ReceiptVerificationError`. Body / request binding is the
    caller's job (`response_sha256` / `request_sha256`), exactly as in the SDK verifiers."""
    if not isinstance(receipt, Mapping):
        raise ReceiptVerificationError("receipt must be a JSON object")
    if network not in (NETWORK_TESTNET, NETWORK_MAINNET):
        raise ReceiptVerificationError(f"unsupported verifier network {network!r}")
    signature = receipt.get("gateway_signature")
    if not isinstance(signature, str) or re.fullmatch(r"[0-9a-f]{128}", signature) is None:
        raise ReceiptVerificationError("gateway_signature must be 64-byte lowercase hex")
    fields = {key: value for key, value in receipt.items() if key != "gateway_signature"}
    scheme = fields.get("scheme")
    channel = fields.get("payment_kind") == "channel"
    model: type[ReceiptCommon]
    if scheme == RECEIPT_SCHEME:
        if "network" in fields or "gateway_origin" in fields:
            raise ReceiptVerificationError("a kasgate-receipt-v1 carries no network or gateway_origin")
        if network != V1_RECEIPT_NETWORK:
            raise ReceiptVerificationError(
                f"kasgate-receipt-v1 has no network binding and is valid on {V1_RECEIPT_NETWORK} only, not {network}"
            )
        model = ChannelReceiptFields if channel else ReceiptFields
    elif scheme == RECEIPT_SCHEME_V2:
        if fields.get("network") != network:
            raise ReceiptVerificationError(
                f"receipt network {fields.get('network')!r} differs from the expected network {network!r}"
            )
        if gateway_origin is not None and fields.get("gateway_origin") != gateway_origin:
            raise ReceiptVerificationError(
                f"receipt gateway_origin {fields.get('gateway_origin')!r} differs from {gateway_origin!r}"
            )
        model = ChannelReceiptFieldsV2 if channel else ReceiptFieldsV2
    else:
        raise ReceiptVerificationError(f"unknown receipt scheme {scheme!r}")
    try:
        validated = model.model_validate(fields)
    except ValueError as exc:
        raise ReceiptVerificationError(f"malformed receipt: {exc}") from exc
    if isinstance(validated, ReceiptFieldsV2) and validated.kusdt_settlement is not None:
        if validated.kusdt_settlement.network != validated.network:
            raise ReceiptVerificationError("kusdt_settlement.network does not match receipt network")
        if validated.kusdt_settlement.txid != validated.txid:
            raise ReceiptVerificationError("kusdt_settlement.txid does not match receipt txid")
    allowed = {pubkeys} if isinstance(pubkeys, str) else set(pubkeys)
    key_id = str(fields["key_id"])
    if key_id not in allowed:
        raise ReceiptVerificationError("receipt key_id is not a trusted receipt signing key")
    if not verify_schnorr(receipt_digest(fields), bytes.fromhex(key_id), bytes.fromhex(signature)):
        raise ReceiptVerificationError("gateway_signature does not verify over the receipt")
    if response_body is not None:
        if hashlib.sha256(response_body).hexdigest() != fields["response_sha256"]:
            raise ReceiptVerificationError("response_sha256 does not match response body")
        if "response_bytes" in fields and fields["response_bytes"] != len(response_body):
            raise ReceiptVerificationError("response_bytes does not match response body length")
    return dict(receipt)


PAY_STABLECOIN_ENDPOINT_SLUG: Final = "kasgate-pay-stablecoin"
PAY_STABLECOIN_REQUEST_TAG: Final = "kasgate-pay-stablecoin-v1"


def stablecoin_request_sha256(session_id: str, settlement_id: str) -> str:
    """The request binding of a stablecoin settlement receipt: the Pay session and the settlement record."""
    return hashlib.sha256(f"{PAY_STABLECOIN_REQUEST_TAG}\n{session_id}\n{settlement_id}".encode()).hexdigest()


def sign_stablecoin_settlement_receipt(
    settings: Settings, block: StablecoinSettlementBlock, *, settled_at: str | None = None
) -> dict[str, Any] | None:
    """Wave 4B: the signed kasgate-receipt-v2 of a finished KasGate Pay stablecoin settlement, or None without a
    RECEIPT_SIGNING_KEY. Always v2 (network + origin bound); txid is the buyer's Kaspa txid, response_sha256 the
    sha256 of the canonical stablecoin_settlement block, which is itself signed inside the receipt."""
    secret = signing_secret(settings)
    if secret is None:
        return None
    block_json = block.model_dump(mode="json", exclude_none=True)
    fields = ReceiptFieldsV2(
        endpoint_slug=PAY_STABLECOIN_ENDPOINT_SLUG,
        key_id=public_key_from_secret(secret).hex(),
        request_sha256=stablecoin_request_sha256(block.session_id, block.settlement_id),
        response_sha256=hashlib.sha256(canonical_json(block_json).encode("utf-8")).hexdigest(),
        response_status=200,
        settled_at=settled_at or settled_at_now(),
        txid=block.buyer_kas_txid,
        network=settings.kaspa_network,
        gateway_origin=receipt_gateway_origin(settings),
        stablecoin_settlement=block,
    )
    return _sign_fields(secret, fields.model_dump(mode="json", exclude_none=True))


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
        include_response_bytes: bool = False,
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
        self._include_response_bytes = include_response_bytes

    def _sign(self, response_sha256: str, response_bytes: int | None = None) -> dict[str, Any] | None:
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
                response_bytes=response_bytes,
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
            response_bytes=response_bytes,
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
        total_bytes = 0
        async for chunk in self.body_iterator:
            data = chunk if isinstance(chunk, bytes) else str(chunk).encode(self.charset)
            digest.update(data)
            total_bytes += len(data)
            await send({"type": "http.response.body", "body": data, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        try:
            receipt = await asyncio.to_thread(
                self._sign,
                digest.hexdigest(),
                total_bytes if self._include_response_bytes else None,
            )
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
    is_kasrelay = bool(getattr(request.state, "is_kasrelay", False))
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
            txid=txid,
            include_response_bytes=is_kasrelay,
        )
    body = bytes(response.body)
    body_hash = hashlib.sha256(body).hexdigest()
    if settings.response_hash_enabled:
        response.headers[HEADER_RESPONSE_HASH] = body_hash
    if fingerprint is None:
        return response
    receipt = await asyncio.to_thread(
        sign_receipt,
        settings,
        endpoint_slug=endpoint_slug,
        request_sha256=fingerprint,
        response_sha256=body_hash,
        response_status=response.status_code,
        txid=txid,
        response_bytes=len(body) if is_kasrelay else None,
    )
    if receipt is None:
        return response
    request.state.signed_receipt = receipt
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
    is_kasrelay = bool(getattr(request.state, "is_kasrelay", False))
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
            include_response_bytes=is_kasrelay,
        )
    body = bytes(response.body)
    body_hash = hashlib.sha256(body).hexdigest()
    if settings.response_hash_enabled:
        response.headers[HEADER_RESPONSE_HASH] = body_hash
    if fingerprint is None:
        return response
    try:
        receipt = await asyncio.to_thread(
            sign_channel_receipt,
            settings,
            endpoint_slug=endpoint_slug,
            request_sha256=fingerprint,
            response_sha256=body_hash,
            response_status=response.status_code,
            channel_id=channel_id,
            sequence=sequence,
            settled_sompi=settled_sompi,
            response_bytes=len(body) if is_kasrelay else None,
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
    return request_fingerprint(request.method, request_target(request.scope), body_hash)


router: APIRouter = APIRouter(prefix="/v1", tags=["public"])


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


# Wave 4B: the KasGate Pay stablecoin settlement routes (/v1/pay/stablecoin/*) are mounted on this /v1 router, so they
# ship without touching app/main.py (outside the PR-4B-1 file boundary). Imported last: app.pay_routes imports this
# module's signing helpers, which are all defined above.
from app.pay_routes import router as _pay_stablecoin_router  # noqa: E402

router.include_router(_pay_stablecoin_router)
