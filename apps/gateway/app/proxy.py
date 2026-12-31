"""Paywalled wildcard reverse proxy: the HTTP 402 handshake for `/p/{slug}[/{path}]`.

Request lifecycle (CONTRACT v2)
-------------------------------
1. Resolve the active endpoint (404) and check the HTTP method (405).
2. Pre-flight everything that can fail without a payment (path, body size, upstream headers, upstream URL).
3. No `PAYMENT-SIGNATURE` -> issue a challenge: a fresh payment nonce, `PaymentRequired` bound to it and stored in Redis
   as `kasgate:nonce:{nonce}` (JSON of the challenge plus the endpoint slug, EX `payment_max_age_seconds`), then 402.
4. Decode the signature (bad header -> 402 `invalid_payment_header` / `wrong_network`, with a fresh challenge).
5. Load `required` FROM the stored nonce, never recompute it. A missing or expired nonce -> 402 `payment_expired` with a
   fresh `PAYMENT-REQUIRED`. A settlement that already exists for the txId may be re-delivered (see below) or is 409.
6. `engine.verify()` (pure, network-free) runs BEFORE any lock, so garbage never touches the replay locks.
7. Take the Redis replay lock `SET kasgate:tx:{txId} NX EX 600` BEFORE `engine.resolve_inputs` / `engine.settle` and
   before anything is forwarded. A held lock -> 409 `payment_replayed`. ONLY a verification failure releases it;
   success keeps it.
8. `engine.resolve_inputs` then `engine.settle` (submit + finality), then INSERT the SETTLED settlement (unique `tx_id`
   and `payment_nonce`; an IntegrityError is 409), then consume the nonce (GETDEL), then forward upstream.
9. Return the upstream response with `PAYMENT-RESPONSE` (or 502 `upstream_error`, still with `PAYMENT-RESPONSE`).

k402 ``kaspa-utxo`` (CONTRACT v2.9)
---------------------------------
Every 402 is also a k402 offer body: ``{"k402": "0.2", "accepts": [<kaspa-exact-v1 terms>, <kaspa-utxo offer>]}``. The
offer is stored as `kasgate:k402:{payment_id}` (slug, the offer, and an internal 32-hex settlement nonce). An unmodified
k402 client pays it itself and retries with `X-K402-Payment: kaspa-utxo <txid> <payment_id>`; the gateway then
1. loads the offer (unknown/expired -> 402 `payment_expired`; another slug -> 402 `invalid_payment_header`),
2. takes `SET kasgate:k402lock:{payment_id} NX` and the SHARED `SET kasgate:tx:{txId} NX`, so one txId can never be
   claimed through both bindings,
3. runs `engine.verify_k402` (node lookup; output 0 = merchant exact, output 1 = treasury exact, by index and script;
   no payload or payerProof). `payment_not_found` is a 402 so k402 clients retry the same header,
4. stores the settlement (unique `tx_id`, `payment_nonce` and `k402_payment_id`) and consumes the offer.

kaspa-x402 ``exact`` / ``kaspa-exact-v2`` standard-native (CONTRACT v2.10)
-----------------------------------------------------------------------
Every fresh-challenge 402 also offers the community kaspa-x402 binding. The `PAYMENT-REQUIRED` header becomes ONE
x402 v2 envelope (`PaymentRequiredEnvelope`): `accepts = [<exact kaspa-exact-v2 entry>, <kaspa-exact-v1 terms>]`, the
payment-identifier extension, `resource.url` = the public request URL, and the kaspa-exact-v1 terms mirrored at the
top level for pre-v2.10 readers. The body keeps the k402 shape and appends the exact entry to its `accepts` list. The
exact entry pays the merchant the SAME locked sompi amount as the v1 challenge (USD endpoints: the same single oracle
quote), with NO platform fee; it is stored as `kasgate:exact:{slug}:{paymentRequirementsHash}` with the locked rate.
A PAYMENT-SIGNATURE whose JSON is an x402 v2 PaymentPayload (`accepted` / `payload`) takes `_pay_with_exact_v2`:
`accepted` must be a stored offer for this slug, `requestHash` must equal the gateway's own fingerprint of method +
public URL + body + requirements, then the pure verifier, `SET kasgate:pid:{payment identifier} NX` and the SHARED
`SET kasgate:tx:{txId} NX`, node lookup, submit with `accepted` finality, a settlement row with payment_scheme
`kaspa-exact-v2` and fee 0, and a `PAYMENT-RESPONSE` SettlementResponse. Retrying the same payment identifier with
the same request and transaction is idempotent (redelivery rules below); the same identifier with another request is
a 409 conflict.

Redelivery: the same txId + nonce + slug (and the same payer, method and path) whose settlement has no upstream
status or a 5xx one, inside `redelivery_window_seconds` and below `redelivery_max_attempts` deliveries, is
forwarded again and counted in `Settlement.delivery_attempts`. Anything else for a settled txId is 409.
"""

import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Final, cast
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from kaspa import PublicKey, verify_message
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.agent_budgets import (
    AgentBudgetRejection,
    debit_agent_budget_key,
    refund_agent_budget_debit,
    resolve_active_agent_key_identity,
)
from app.agent_listings import buyer_visible_listing
from app.bazaar import (
    HEADER_NAME_CHARS,
    PAYMENT_REQUIRED_HEADER_LIMIT,
    header_bazaar_candidates,
    header_text,
)
from app.bip340 import verify_schnorr
from app.channel_gateway import (
    channel_offer_for,
    channel_rejection,
    channel_snapshot_offer,
    channels_accepted_on,
    snapshot_of,
)
from app.channels import ChannelError, VoucherRejected, check_voucher, decode_voucher_header
from app.channels.voucher import ChannelNetwork, voucher_digest
from app.config import Settings, get_settings
from app.deps import (
    PaymentVerifier,
    RateProvider,
    VerifiedPaymentLike,
    get_db_session,
    get_engine,
    get_http_client,
    get_oracle,
    get_redis,
)
from app.exact_v2 import ExactV2Verification, check_authorization_expiry
from app.failed_delivery import credit_if_exhausted, credit_policy_for
from app.fees import endpoint_x402_fee_bps, is_kasrelay_endpoint, kasrelay_settlement_route
from app.kaspa_types import payer_public_key as payer_public_key
from app.models import (
    DELIVERY_CREDITED,
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_PENDING,
    FAILURE_CONNECT_ERROR,
    FAILURE_OVERSIZED,
    FAILURE_TIMEOUT,
    FAILURE_UPSTREAM_5XX,
    PREPAID_DEBIT_DEBITED,
    PREPAID_DEBIT_REFUNDED,
    TRIAL_CALL_REFUNDED,
    TRIAL_CALL_USED,
    Channel,
    ChannelStatus,
    Endpoint,
    Merchant,
    PrepaidBalance,
    PrepaidDebit,
    PrepaidLedgerEntry,
    PriceCurrency,
    Settlement,
    SettlementStatus,
    TrialCall,
    TrialDailyCount,
    TrialUsage,
)
from app.mpp import (
    HEADER_AUTHORIZATION,
    HEADER_PAYMENT_RECEIPT,
    HEADER_WWW_AUTHENTICATE,
    MPP_INTENT_CHARGE,
    MPP_INTENT_SESSION,
    MppChargeQuote,
    MppParseError,
    MppPrepaidPayload,
    MppRawTxPayload,
    MppRequestContext,
    MppTxidPayload,
    StoredMppChallenge,
    build_payment_receipt_header,
    consume_mpp_challenge,
    gateway_realm,
    is_mpp_authorization_header,
    issue_mpp_charge_header,
    issue_mpp_session_header,
    load_mpp_challenge,
    mpp_challenge_key,
    parse_mpp_authorization,
    quoted_charge_terms,
    resolve_raw_tx_id,
    verify_mpp_challenge_binding,
)
from app.oracle import OracleUnavailableError, usd_value
from app.payments import PaymentVerificationError, RpcUnavailableError
from app.pricing_abuse import (
    InvalidPricePinError,
    circuit_broken_response,
    invalid_price_pin_response,
    is_endpoint_circuit_broken,
    parse_price_pin_headers,
    price_drift_exceeded_response,
)
from app.private402 import (
    HEADER_ENCRYPTED,
    HEADER_PRIVATE_INDEX,
    PRIVATE_FORWARDED_HEADERS,
    PRIVATE_UNSUPPORTED_METHODS,
    EnvelopeShapeError,
    attach_private402,
    check_envelope_shape,
    encrypted_flag,
    private402_metadata,
    private_upstream_headers,
    request_target,
)
from app.private_hd import (
    DerivedAddress,
    PrivateAddressError,
    allocate_derived_address,
    uses_derived_addresses,
)
from app.receipts import finalize_settled_response
from app.schemas import (
    HEADER_AGENT_BUDGET_KEY,
    HEADER_CHANNEL_VOUCHER,
    HEADER_FAILED_DELIVERY_CREDIT,
    HEADER_K402_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    HEADER_PREPAID_RECEIPT,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
    HEADER_TRIAL_CALL,
    HEADER_TRIAL_LIMIT,
    HEADER_TRIAL_OFFER,
    HEADER_TRIAL_RECEIPT,
    HEADER_TRIAL_REMAINING,
    HEADER_X_PAYMENT,
    K402_VERSION,
    MAX_HEADER_BYTES,
    NONCE_RE,
    PREPAID_EMPTY_BODY_HASH,
    PROXY_PATH_PREFIX,
    ChannelOffer,
    K402PaymentHeader,
    K402UtxoOffer,
    KasRelayChallengeMetadata,
    PaymentRequired,
    PaymentRequiredEnvelope,
    PaymentRequiredExtra,
    PaymentResponse,
    PaymentScheme,
    PaymentSignature,
    PrepaidDebitHeader,
    PrepaidOffer,
    PrepaidReceipt,
    Private402Metadata,
    TrialCallHeader,
    TrialOffer,
    TrialReceipt,
    X402ErrorBody,
    build_prepaid_debit_message,
    build_trial_call_message,
    compute_fee_split,
    min_price_sompi,
    new_k402_payment_id,
    new_k402_tag,
    new_payment_nonce,
    payer_proof_message,
    payment_payload,
    prepaid_body_hash,
    usd_micros_to_prepaid_sompi,
    usd_micros_to_sompi,
)
from app.security import (
    HOP_BY_HOP_HEADERS,
    PAYMENT_HEADERS,
    RATE_LIMIT_TRIAL_CALLS,
    RATE_LIMIT_UNPAID_PROXY,
    SelfFeedRejectedError,
    UpstreamTargetForbiddenError,
    allow_own_ip,
    auth_domain,
    build_self_feed_client,
    check_upstream_target,
    decrypt_headers,
    enforce_rate_limit,
    is_self_feed_request_url,
    is_upstream_admin,
    rate_limit_subject,
    resolves_to_own_ip,
    self_feed_target,
)
from app.webhooks import enqueue_event, settlement_event_data
from app.x402_v2 import (
    EXACT_V2_FINALITY,
    EXACT_V2_PROFILE,
    EXACT_V2_TRANSACTION_ENCODING,
    ExactV2PaymentPayload,
    ExactV2Requirements,
    KasGateSettlementExtension,
    KaspaSettlementExtension,
    SettlementExtensions,
    SettlementResponse,
    canonical_json,
    decode_header_json,
    http_request_hash,
    payment_requirements_hash,
)

logger = logging.getLogger("kasgate.proxy")

REPLAY_LOCK_PREFIX: Final = "kasgate:tx:"
REPLAY_LOCK_TTL_SECONDS: Final = 600
NONCE_KEY_PREFIX: Final = "kasgate:nonce:"
NONCE_LOCK_PREFIX: Final = "kasgate:noncelock:"
K402_OFFER_PREFIX: Final = "kasgate:k402:"
K402_LOCK_PREFIX: Final = "kasgate:k402lock:"
SCHEME_V1: Final[PaymentScheme] = "kaspa-exact-v1"
SCHEME_K402: Final[PaymentScheme] = "k402-kaspa-utxo"
SCHEME_EXACT_V2: Final[PaymentScheme] = "kaspa-exact-v2"
EXACT_OFFER_PREFIX: Final = "kasgate:exact:"
EXACT_OFFER_LOCK_PREFIX: Final = "kasgate:exactlock:"
PAYMENT_IDENTIFIER_LOCK_PREFIX: Final = "kasgate:pid:"
# kaspa-exact-v2 PaymentPayloads carry a whole transaction, so they get a larger header budget than v1 headers.
MAX_EXACT_V2_HEADER_BYTES: Final = 65_536
DELIVERY_LOCK_PREFIX: Final = "kasgate:delivery:"
DELIVERY_LOCK_TTL_SECONDS: Final = 60


def _delivery_lock_ttl() -> int:
    """The in-flight marker outlives one full upstream attempt (UPSTREAM_TIMEOUT_SECONDS) with a margin."""
    return max(DELIVERY_LOCK_TTL_SECONDS, math.ceil(get_settings().upstream_timeout_seconds) + 30)


DEAD_LETTER_KEY: Final = "kasgate:deadletter:settlements"
SERVICE_UNAVAILABLE_RETRY_SECONDS: Final = "5"
# CONTRACT v2.14: delivery outcomes that could not be stored (the settlement stays `pending`, never credited).
DELIVERY_OUTCOME_DEAD_LETTER_KEY: Final = "kasgate:deadletter:delivery-outcomes"
MAX_REQUEST_BODY_BYTES: Final = 10 * 1024 * 1024
MAX_RESPONSE_BODY_BYTES: Final = 32 * 1024 * 1024
USD_QUANTUM: Final = Decimal("0.00000001")
# A Cloudflare challenge in front of the seller's API (bot fight mode, a managed or JS challenge, a WAF challenge
# rule): Cloudflare marks every challenge response it serves with this header. Its page is Cloudflare's, not the
# seller's answer, so after payment it counts as a failed delivery (see is_upstream_challenge).
HEADER_CF_MITIGATED: Final = "cf-mitigated"
CF_MITIGATED_CHALLENGE: Final = "challenge"
# A Cloudflare edge BLOCK page (a WAF / IP / country block, error 1020 and friends) carries no cf-mitigated header, so
# it is recognised only by every one of: status 403, "Server: cloudflare", an HTML content type, a small body, and at
# least CF_BLOCK_MIN_MARKERS distinct markers the edge's own page emits, one of them a structural element id (see
# is_cloudflare_block_page). The body is already buffered under MAX_RESPONSE_BODY_BYTES; a larger one is not inspected.
CF_BLOCK_STATUS: Final = 403
CF_BLOCK_SERVER: Final = "cloudflare"
CF_BLOCK_MAX_BODY_BYTES: Final = 64 * 1024
CF_BLOCK_MIN_MARKERS: Final = 3
CF_BLOCK_STRUCTURAL_MARKERS: Final = (
    re.compile(r"""id\s*=\s*["']cf-wrapper["']"""),
    re.compile(r"""id\s*=\s*["']cf-error-details["']"""),
)
CF_BLOCK_TEXT_MARKERS: Final = (
    re.compile(r"<title>\s*attention required!? \|\s*cloudflare\s*</title>"),
    re.compile(r"sorry, you have been blocked"),
    re.compile(r"""class\s*=\s*["'][^"']*\bcf-error-code\b"""),
    re.compile(r"/cdn-cgi/styles/cf\.errors\.css"),
    re.compile(r"cloudflare ray id:"),
)
PROXIED_METHODS: Final = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

# Request headers that are never copied to the upstream: identity of the payer, framing, and hop-by-hop fields.
_DROPPED_REQUEST_HEADERS: Final[frozenset[str]] = (
    HOP_BY_HOP_HEADERS
    | PAYMENT_HEADERS
    | frozenset(
        {
            "host",
            "content-length",
            "accept-encoding",
            "cookie",
            "forwarded",
            "x-forwarded-for",
            "x-forwarded-host",
            "x-forwarded-proto",
            "x-forwarded-port",
            "x-real-ip",
        }
    )
    | PRIVATE_FORWARDED_HEADERS
)
# Cache / validator headers from an upstream must never reach the client: Cloudflare (and other
# CDNs) would otherwise cache a paid /p/* body and serve it for free. Forced no-store is applied
# centrally by NoStorePaidMiddleware; these names are also stripped when relaying upstream bytes.
_UPSTREAM_CACHE_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "cache-control",
        "pragma",
        "expires",
        "surrogate-control",
        "cdn-cache-control",
        "cloudflare-cdn-cache-control",
        "age",
        "etag",
        "last-modified",
    }
)
_NO_STORE_CACHE_CONTROL: Final[str] = "no-store, private"
_NO_STORE_PRAGMA: Final[str] = "no-cache"

# Upstream response headers that are never returned to the agent.
_DROPPED_RESPONSE_HEADERS: Final[frozenset[str]] = (
    HOP_BY_HOP_HEADERS
    | PAYMENT_HEADERS
    | _UPSTREAM_CACHE_HEADERS
    | frozenset({"content-length", "content-encoding", "set-cookie", "set-cookie2"})
)


def is_no_store_path(path: str) -> bool:
    """Paywalled proxy responses, plus quote / balance / refund-status reads (they must not be cached)."""
    if path == PROXY_PATH_PREFIX or path.startswith(f"{PROXY_PATH_PREFIX}/"):
        return True
    if path == "/v1/quote" or path.startswith("/v1/quote/"):
        return True
    if path == "/v1/prepaid/balance":
        return True
    return path == "/v1/prepaid/refunds/status" or path.startswith("/v1/prepaid/refunds/status/")


def apply_no_store(headers: MutableHeaders) -> None:
    """Drop cache validators and force Cache-Control: no-store, private plus Pragma: no-cache."""
    for name in _UPSTREAM_CACHE_HEADERS:
        del headers[name]
    headers["Cache-Control"] = _NO_STORE_CACHE_CONTROL
    headers["Pragma"] = _NO_STORE_PRAGMA


class NoStorePaidMiddleware:
    """Force no-store on every /p/* response (402, paid 200, redelivery, trial/prepaid, errors).

    Also covers GET /v1/quote/*, GET /v1/prepaid/balance and /v1/prepaid/refunds/status, so those
    reads cannot be cached either. Applied as outermost middleware so no later layer overwrites it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_no_store_path(str(scope.get("path", ""))):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                apply_no_store(MutableHeaders(scope=message))
            await send(message)

        await self.app(scope, receive, send_no_store)


_VERIFICATION_CODES: Final[frozenset[str]] = frozenset(
    {"invalid_payment_header", "underpaid", "invalid_fee_split", "wrong_network", "tx_rejected"}
)
_EXACT_V2_VERIFICATION_CODES: Final[frozenset[str]] = _VERIFICATION_CODES | {"invalid_exact_payment"}
_K402_VERIFICATION_CODES: Final[frozenset[str]] = _VERIFICATION_CODES | {"payment_not_found"}

router = APIRouter(tags=["proxy"])


def lock_key(tx_id: str) -> str:
    return f"{REPLAY_LOCK_PREFIX}{tx_id}"


def nonce_key(nonce: str) -> str:
    return f"{NONCE_KEY_PREFIX}{nonce}"


def nonce_lock_key(nonce: str) -> str:
    return f"{NONCE_LOCK_PREFIX}{nonce}"


def k402_offer_key(payment_id: str) -> str:
    return f"{K402_OFFER_PREFIX}{payment_id}"


def k402_lock_key(payment_id: str) -> str:
    return f"{K402_LOCK_PREFIX}{payment_id}"


def exact_offer_key(slug: str, requirements_hash: str) -> str:
    return f"{EXACT_OFFER_PREFIX}{slug}:{requirements_hash}"


def exact_offer_lock_key(offer_key: str) -> str:
    """kasgate-private-402-v1: claim on one private exact-v2 offer while its payment settles."""
    return f"{EXACT_OFFER_LOCK_PREFIX}{offer_key}"


def payment_identifier_lock_key(payment_identifier: str) -> str:
    return f"{PAYMENT_IDENTIFIER_LOCK_PREFIX}{payment_identifier}"


def delivery_lock_key(tx_id: str) -> str:
    return f"{DELIVERY_LOCK_PREFIX}{tx_id}"


# ---------------------------------------------------------------- response helpers


def _error(
    status_code: int,
    error: str,
    message: str,
    *,
    required: PaymentRequired | None = None,
    offer: K402UtxoOffer | None = None,
    exact: ExactV2Requirements | None = None,
    envelope: PaymentRequiredEnvelope | None = None,
    headers: dict[str, str] | None = None,
    channel: ChannelOffer | None = None,
    kasrelay: KasRelayChallengeMetadata | None = None,
) -> JSONResponse:
    """x402 error response. `error` outside the X402ErrorBody vocabulary yields a plain `{error, message}` body.

    With `required`, `accepts` lists the v1 terms (also sent as `PAYMENT-REQUIRED`); with `offer` too, the body is a
    k402 offer body (`k402` set, the `kaspa-utxo` offer appended). With `exact` the kaspa-exact-v2 entry is appended
    too, and `envelope` (CONTRACT v2.10) replaces the flat v1 `PAYMENT-REQUIRED` header. Every 503 carries
    `Retry-After`; 429 callers pass the limiter's own `Retry-After`.
    """
    out_headers = dict(headers or {})
    if status_code == 503:
        out_headers.setdefault("Retry-After", SERVICE_UNAVAILABLE_RETRY_SECONDS)
    accepts: list[dict[str, object]] | None = None
    if required is not None:
        out_headers[HEADER_PAYMENT_REQUIRED] = envelope.to_header() if envelope is not None else required.to_header()
        v1_offer: dict[str, object] = required.model_dump(mode="json", exclude_none=True)
        v1_offer["maxTimeoutSeconds"] = required.maxTimeoutSeconds or get_settings().payment_max_age_seconds
        accepts = [v1_offer]
        if offer is not None:
            accepts.append(offer.model_dump(mode="json"))
        if exact is not None:
            accepts.append(exact.wire())
        if channel is not None:
            accepts.append(channel.model_dump(mode="json"))
    extensions_body: dict[str, Any] | None = None
    if kasrelay is not None:
        extensions_body = {"kasgate": {"kasrelay": kasrelay.model_dump(mode="json")}}
    if envelope is not None and envelope.extensions is not None and envelope.extensions.bazaar is not None:
        extensions_body = extensions_body or {}
        extensions_body["bazaar"] = envelope.extensions.bazaar
    try:
        content = X402ErrorBody.model_validate(
            {
                "error": error,
                "message": message,
                "k402": K402_VERSION if accepts is not None and offer is not None else None,
                "accepts": accepts,
                "extensions": extensions_body,
            }
        ).model_dump(mode="json")
        if content.get("trial") is None:
            content.pop("trial", None)
    except ValueError:
        content = {"error": error, "message": message}
    return JSONResponse(status_code=status_code, content=content, headers=out_headers)


def _bazaar_is_subpath(request: Request, endpoint: Endpoint) -> bool:
    prefix = f"{PROXY_PATH_PREFIX}/{endpoint.slug}"
    path = request.url.path
    return path.startswith(prefix + "/") and bool(path[len(prefix) + 1 :])


def _bazaar_template(endpoint: Endpoint, request: Request) -> str:
    if endpoint.slug != "gatekeeper":
        return ""
    from app.openapi_discovery import GATEKEEPER_SUBPATHS

    parts = request.url.path.strip("/").split("/")
    for method, template, _, _ in GATEKEEPER_SUBPATHS:
        expected = template.strip("/").split("/")
        if (
            method == request.method.lower()
            and len(parts) == len(expected)
            and any("{" in item for item in expected)
            and all(item.startswith("{") or item == actual for item, actual in zip(expected, parts, strict=True))
        ):
            return template
    return ""


def resource_url(request: Request) -> str:
    """The public URL of this request: the x402 `resource.url` and the URL of the request fingerprint.

    `PUBLIC_BASE_URL` + the raw (still percent-encoded) path + the raw query, which is what a WHATWG client calling
    the gateway at its public URL has as `new URL(...).href` without the fragment.
    """
    raw_path = request.scope.get("raw_path")
    path = raw_path.decode("latin-1").split("?", 1)[0] if isinstance(raw_path, bytes) else request.url.path
    query = request.scope.get("query_string", b"")
    query_text = query.decode("latin-1") if isinstance(query, bytes) else ""
    return f"{get_settings().public_base_url}{path}" + (f"?{query_text}" if query_text else "")


def _exact_settlement_header(settlement: Settlement, payment_output_index: int) -> str:
    usd = settlement.usd_value_at_settlement if settlement.usd_value_at_settlement is not None else Decimal(0)
    return SettlementResponse(
        success=True,
        transaction=settlement.tx_id,
        network=get_settings().kaspa_network,
        payer=settlement.payer_address or "",
        amount=str(settlement.amount_sompi),
        extensions=SettlementExtensions(
            kaspa=KaspaSettlementExtension(
                exactProfile=EXACT_V2_PROFILE,
                paymentOutputIndex=payment_output_index,
                finality=EXACT_V2_FINALITY,
                requestHash=settlement.request_hash or "",
                transactionEncoding=EXACT_V2_TRANSACTION_ENCODING,
            ),
            kasgate=KasGateSettlementExtension(platformFeeSompi="0", usdValueAtSettlement=usd.quantize(USD_QUANTUM)),
        ),
    ).to_header()


def _payment_response_header(verified_tx_id: str, usd: Decimal) -> str:
    return PaymentResponse(
        txId=verified_tx_id,
        network=get_settings().kaspa_network,
        usdValueAtSettlement=usd.quantize(USD_QUANTUM),
    ).to_header()


# ---------------------------------------------------------------- request preparation


@dataclass(frozen=True)
class PreparedUpstream:
    url: httpx.URL
    headers: list[tuple[str, str]]
    body: bytes
    # True only for a URL that self_feed_target rewrote to the gateway's own loopback /internal/feeds/*. Such a call
    # goes through the dedicated loopback client instead of the SSRF-guarded upstream client (which refuses loopback).
    self_feed: bool = False
    # True only for an admin-flagged merchant's endpoint: its call may connect to the gateway's own public IP(s).
    own_ip_allowed: bool = False


class RequestRejectedError(Exception):
    def __init__(self, status_code: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message


def build_upstream_url(upstream_url: str, path_suffix: str, query: str) -> httpx.URL:
    """Append `path_suffix` to the endpoint's upstream URL path and merge the query string.

    The scheme and authority always come from the stored upstream URL, never from the request.
    """
    segments = path_suffix.split("/") if path_suffix else []
    if any(segment in {".", ".."} for segment in segments) or "\x00" in path_suffix or "\\" in path_suffix:
        raise RequestRejectedError(400, "bad_request", "path traversal segments are not allowed")
    base = httpx.URL(upstream_url)
    base_path = base.path if base.path else "/"
    if path_suffix:
        joined = base_path.rstrip("/") + "/" + quote(path_suffix.lstrip("/"), safe="/:@!$&'()*+,;=-._~%")
    else:
        joined = base_path
    queries = [part for part in (base.query.decode("ascii"), query) if part]
    raw_path = joined + ("?" + "&".join(queries) if queries else "")
    return httpx.URL(scheme=base.scheme, host=base.host, port=base.port, raw_path=raw_path.encode("ascii"))


def build_upstream_headers(
    incoming: Iterable[tuple[str, str]], merchant_headers: dict[str, str]
) -> list[tuple[str, str]]:
    connection_tokens = {
        token.strip().lower()
        for name, value in incoming
        if name.lower() == "connection"
        for token in value.split(",")
        if token.strip()
    }
    overridden = {name.lower() for name in merchant_headers}
    forwarded = [
        (name, value)
        for name, value in incoming
        if name.lower() not in _DROPPED_REQUEST_HEADERS
        and name.lower() not in connection_tokens
        and name.lower() not in overridden
        and not (name.lower() == "authorization" and is_mpp_authorization_header(value))
    ]
    return forwarded + list(merchant_headers.items())


async def _read_body(request: Request) -> bytes:
    """The request body, read once under MAX_REQUEST_BODY_BYTES; later calls return the same bytes."""
    cached = getattr(request.state, "raw_body", None)
    if isinstance(cached, bytes):
        return cached
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_REQUEST_BODY_BYTES:
        raise RequestRejectedError(413, "payload_too_large", "request body exceeds the gateway limit")
    chunks: list[bytes] = []
    size = 0
    digest = hashlib.sha256()
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BODY_BYTES:
            raise RequestRejectedError(413, "payload_too_large", "request body exceeds the gateway limit")
        chunks.append(chunk)
        digest.update(chunk)
    request.state.body_sha256 = digest.hexdigest()
    body = b"".join(chunks)
    request.state.raw_body = body
    return body


async def _refuse_own_target(endpoint: Endpoint, url: httpx.URL) -> None:
    """N6 at request time (covers endpoints stored before the check and the buyer's path suffix): never call the
    gateway's own hostnames / IPs or any internal /_* path, unless the endpoint's merchant is admin-flagged."""
    settings = get_settings()
    built = str(url.copy_with(query=None))
    try:
        check_upstream_target(built, endpoint.merchant_id, settings)
    except UpstreamTargetForbiddenError as exc:
        raise RequestRejectedError(400, "bad_request", str(exc)) from exc
    if not is_upstream_admin(endpoint.merchant_id, settings) and await resolves_to_own_ip(
        url.host, url.port or (443 if url.scheme == "https" else 80), settings
    ):
        raise RequestRejectedError(400, "bad_request", "upstream_url may not target this gateway's own public IP")


async def _prepare_upstream(request: Request, endpoint: Endpoint, path_suffix: str) -> PreparedUpstream:
    url = build_upstream_url(endpoint.upstream_url, path_suffix, request.url.query)
    settings = get_settings()
    try:
        own_feed = self_feed_target(
            endpoint.upstream_url, url, public_base_url=settings.public_base_url, port=settings.self_feed_port
        )
    except SelfFeedRejectedError as exc:
        raise RequestRejectedError(400, "bad_request", str(exc)) from exc
    if own_feed is None:
        await _refuse_own_target(endpoint, url)
    else:
        url = own_feed
    try:
        merchant_headers = decrypt_headers(endpoint.upstream_headers_encrypted)
    except ValueError as exc:
        logger.error("endpoint %s has unreadable upstream headers: %s", endpoint.slug, exc)
        raise RequestRejectedError(503, "service_unavailable", "endpoint upstream credentials are unavailable") from exc
    body = await _read_body(request)
    headers = private_upstream_headers(
        build_upstream_headers(request.headers.items(), merchant_headers),
        request_target(request.scope),
        encrypted=encrypted_flag(request.headers.getlist(HEADER_ENCRYPTED)),
    )
    return PreparedUpstream(
        url=url,
        headers=headers,
        body=body,
        self_feed=own_feed is not None,
        own_ip_allowed=is_upstream_admin(endpoint.merchant_id, settings),
    )


async def prepare_one_step_upstream(
    endpoint: Endpoint,
    path_suffix: str,
    query: str,
    raw_body: bytes,
    raw_headers: Mapping[str, str],
) -> PreparedUpstream:
    """Build a PreparedUpstream for one-step fund-and-pay with the exact same SSRF and header checks as /p/{slug}."""
    if len(raw_body) > MAX_REQUEST_BODY_BYTES:
        raise RequestRejectedError(413, "payload_too_large", "request body exceeds the gateway limit")
    url = build_upstream_url(endpoint.upstream_url, path_suffix, query)
    settings = get_settings()
    try:
        own_feed = self_feed_target(
            endpoint.upstream_url, url, public_base_url=settings.public_base_url, port=settings.self_feed_port
        )
    except SelfFeedRejectedError as exc:
        raise RequestRejectedError(400, "bad_request", str(exc)) from exc
    if own_feed is None:
        await _refuse_own_target(endpoint, url)
    else:
        url = own_feed
    try:
        merchant_headers = decrypt_headers(endpoint.upstream_headers_encrypted)
    except ValueError as exc:
        logger.error("endpoint %s has unreadable upstream headers: %s", endpoint.slug, exc)
        raise RequestRejectedError(503, "service_unavailable", "endpoint upstream credentials are unavailable") from exc
    headers = build_upstream_headers(raw_headers.items(), merchant_headers)
    return PreparedUpstream(
        url=url,
        headers=headers,
        body=raw_body,
        self_feed=own_feed is not None,
        own_ip_allowed=is_upstream_admin(endpoint.merchant_id, settings),
    )


# ---------------------------------------------------------------- upstream call


class UpstreamFailedError(Exception):
    """No relayable upstream answer. `failure` says why (models.DELIVERY_FAILURES); `status_code` is the real status
    when the upstream did answer but the gateway refused to relay it (oversized body)."""

    def __init__(self, message: str, *, failure: str = FAILURE_CONNECT_ERROR, status_code: int | None = None) -> None:
        super().__init__(message)
        self.failure = failure
        self.status_code = status_code


@dataclass(frozen=True)
class UpstreamResult:
    status_code: int
    headers: list[tuple[str, str]]
    body: bytes


def is_upstream_challenge(headers: httpx.Headers) -> bool:
    """True when the upstream response is a Cloudflare challenge, not the seller's own answer.

    The only signal is Cloudflare's `cf-mitigated: challenge` response header (name case-insensitive, value trimmed
    and case-insensitive, any one copy). Status and body are never used on their own: a seller's own 403, or a
    body that merely reads "Just a moment...", is the seller's answer and is relayed as such.
    """
    return any(value.strip().lower() == CF_MITIGATED_CHALLENGE for value in headers.get_list(HEADER_CF_MITIGATED))


def is_cloudflare_block_page(status_code: int, headers: httpx.Headers, body: bytes) -> bool:
    """True when the upstream response is Cloudflare's own edge block page, not the seller's answer.

    Narrow on purpose, every condition must hold: status 403; "Server: cloudflare" (any one copy, case-insensitive);
    media type text/html; a body of at most CF_BLOCK_MAX_BODY_BYTES (the real page is a few KB; a bigger page is a
    site's own); and at least CF_BLOCK_MIN_MARKERS distinct markers from the page the edge itself renders, including
    at least one of its structural ids (id="cf-wrapper" / id="cf-error-details"). A plain 403, a seller's page behind
    Cloudflare, or a page that merely says "Cloudflare" or "Sorry, you have been blocked" is the seller's answer.
    """
    if status_code != CF_BLOCK_STATUS or len(body) > CF_BLOCK_MAX_BODY_BYTES:
        return False
    if not any(value.strip().lower() == CF_BLOCK_SERVER for value in headers.get_list("server")):
        return False
    content_type = headers.get("content-type", "")
    if content_type.split(";", 1)[0].strip().lower() != "text/html":
        return False
    text = body.decode("utf-8", errors="replace").lower()
    if not any(marker.search(text) for marker in CF_BLOCK_STRUCTURAL_MARKERS):
        return False
    found = sum(1 for marker in (*CF_BLOCK_STRUCTURAL_MARKERS, *CF_BLOCK_TEXT_MARKERS) if marker.search(text))
    return found >= CF_BLOCK_MIN_MARKERS


def _cf_ray(headers: httpx.Headers) -> str:
    """The cf-ray header for the warning log, bounded; never any body."""
    return str(headers.get("cf-ray", "-"))[:64]


async def _call_upstream(client: httpx.AsyncClient, method: str, prepared: PreparedUpstream) -> UpstreamResult:
    if not prepared.self_feed:
        with allow_own_ip(prepared.own_ip_allowed):
            return await _call_upstream_with(client, method, prepared)
    settings = get_settings()
    if not is_self_feed_request_url(prepared.url, settings.self_feed_port):
        raise UpstreamFailedError("upstream request failed: not a self-feed URL")
    async with build_self_feed_client(settings.self_feed_port, settings.upstream_timeout_seconds) as feed_client:
        return await _call_upstream_with(feed_client, method, prepared)


async def _call_upstream_with(client: httpx.AsyncClient, method: str, prepared: PreparedUpstream) -> UpstreamResult:
    try:
        async with asyncio.timeout(get_settings().upstream_timeout_seconds):
            request = client.build_request(
                method, prepared.url, headers=prepared.headers, content=prepared.body or None
            )
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                if is_upstream_challenge(response.headers):
                    # Not the seller's answer: the same failure as an unreachable upstream (connect_error, no
                    # status), so it is refunded, credited and redeliverable exactly like one. Body not read.
                    raise UpstreamFailedError(
                        f"upstream answered HTTP {response.status_code} with a Cloudflare challenge "
                        f"({HEADER_CF_MITIGATED}: {CF_MITIGATED_CHALLENGE}, cf-ray {_cf_ray(response.headers)})"
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BODY_BYTES:
                        raise UpstreamFailedError(
                            "upstream response exceeds the gateway limit",
                            failure=FAILURE_OVERSIZED,
                            status_code=response.status_code,
                        )
                    chunks.append(chunk)
                body = b"".join(chunks)
                raw_content_length = response.headers.get("content-length")
                if (
                    raw_content_length is not None
                    and method.upper() != "HEAD"
                    and response.status_code not in (204, 304)
                    and "content-encoding" not in response.headers
                ):
                    try:
                        expected_length = int(raw_content_length.strip())
                    except ValueError:
                        expected_length = -1
                    if expected_length >= 0 and len(body) != expected_length:
                        raise UpstreamFailedError(
                            f"upstream response truncated ({len(body)} of {expected_length} bytes)",
                            failure=FAILURE_CONNECT_ERROR,
                            status_code=response.status_code,
                        )
                if is_cloudflare_block_page(response.status_code, response.headers, body):
                    # Cloudflare's edge block page, not the seller's answer: treated exactly like a challenge.
                    raise UpstreamFailedError(
                        f"upstream answered HTTP {response.status_code} with a Cloudflare block page "
                        f"(cf-ray {_cf_ray(response.headers)}, {len(body)} bytes)"
                    )
            finally:
                await response.aclose()
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise UpstreamFailedError("upstream request timed out", failure=FAILURE_TIMEOUT) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamFailedError(f"upstream request failed: {type(exc).__name__}") from exc
    return UpstreamResult(
        status_code=response.status_code,
        headers=[
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower() not in _DROPPED_RESPONSE_HEADERS
        ],
        body=body,
    )


def _attach_response_hash(response: Response) -> Response:
    """Set X-KasGate-Response-Hash on a fully buffered proxied 2xx body when the setting is on.

    The digest is SHA-256 over the exact bytes in `response.body` (what the client receives after
    any gateway-side transforms). Streamed responses are left without a hash: a partial digest
    would not match the bytes the client reads.
    """
    if not get_settings().response_hash_enabled:
        return response
    if response.status_code < 200 or response.status_code >= 300:
        return response
    if isinstance(response, StreamingResponse):
        return response
    body = getattr(response, "body", None)
    if not isinstance(body, (bytes, bytearray, memoryview)):
        return response
    response.headers[HEADER_RESPONSE_HASH] = hashlib.sha256(bytes(body)).hexdigest()
    return response


class UpstreamResponse(Response):
    """A response relayed from the upstream (any status, including a seller's own 402).

    It marks the bytes as the seller's, so the route never decorates it: no private402 mirror on an upstream 402.
    """


def _upstream_response(result: UpstreamResult) -> UpstreamResponse:
    response = UpstreamResponse(content=result.body, status_code=result.status_code)
    for name, value in result.headers:
        response.raw_headers.append((name.lower().encode("latin-1"), value.encode("latin-1")))
    return response


def _relay(result: UpstreamResult, payment_response: str) -> Response:
    response = _upstream_response(result)
    response.headers[HEADER_PAYMENT_RESPONSE] = payment_response
    return _attach_response_hash(response)


def _with_private_index(prepared: PreparedUpstream, index: int | None) -> PreparedUpstream:
    """kasgate-private-402-v1: forward exactly one gateway X-KasGate-Private-Index (decimal) when the payment is
    bound to a derived address. Client copies were already stripped by private_upstream_headers."""
    if index is None:
        return prepared
    name = HEADER_PRIVATE_INDEX.lower()
    headers = [(key, value) for key, value in prepared.headers if key.lower() != name]
    return replace(prepared, headers=[*headers, (HEADER_PRIVATE_INDEX, str(index))])


# ---------------------------------------------------------------- lock + persistence helpers


async def _release_payment_locks(redis: Redis, tx_id: str, nonce: str) -> None:
    """Drop the replay lock and the nonce claim after a FAILED verification so the payer can retry."""
    try:
        await redis.delete(lock_key(tx_id), nonce_lock_key(nonce))
    except RedisError:
        logger.error("could not release replay lock for %s; it will expire in %ss", tx_id, REPLAY_LOCK_TTL_SECONDS)


async def _hold_delivery_lock(redis: Redis, tx_id: str) -> None:
    """Mark a delivery as in flight so a redelivery cannot run concurrently with it (best effort)."""
    try:
        await redis.set(delivery_lock_key(tx_id), "1", ex=_delivery_lock_ttl())
    except RedisError:
        logger.warning("could not mark delivery of %s as in flight", tx_id, exc_info=True)


async def _drop_delivery_lock(redis: Redis, tx_id: str) -> None:
    try:
        await redis.delete(delivery_lock_key(tx_id))
    except RedisError:
        logger.warning("could not clear the in-flight delivery marker for %s", tx_id, exc_info=True)


class DeliveryOutcomeError(Exception):
    """The delivery outcome could not be stored. `payload` is the JSON to reconcile from the dead-letter list."""

    def __init__(self, payload: str) -> None:
        super().__init__(payload)
        self.payload = payload


async def _write_delivery_outcome(
    session: AsyncSession, settlement_id: uuid.UUID, outcome: str, failure: str | None, status_code: int | None
) -> None:
    """CONTRACT v2.14: replace `pending` with how this delivery ended. Logs at ERROR and raises DeliveryOutcomeError
    when the store fails (the settlement then stays `pending`, which is never credited)."""
    try:
        await session.execute(
            update(Settlement)
            .where(Settlement.id == settlement_id, Settlement.delivery_outcome.is_distinct_from(DELIVERY_CREDITED))
            .values(upstream_status_code=status_code, delivery_outcome=outcome, delivery_failure=failure)
        )
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        payload = json.dumps(
            {
                "settlementId": str(settlement_id),
                "deliveryOutcome": outcome,
                "deliveryFailure": failure,
                "upstreamStatusCode": status_code,
                "at": datetime.now(UTC).isoformat(),
            },
            sort_keys=True,
        )
        logger.error("could not store the delivery outcome of settlement %s: %s", settlement_id, payload, exc_info=True)
        raise DeliveryOutcomeError(payload) from exc


async def _record_upstream_status(session: AsyncSession, settlement_id: uuid.UUID, status_code: int | None) -> None:
    """A relayed upstream answer: `delivered` below 500, `failed` (upstream_5xx) from 500.

    Raises DeliveryOutcomeError when the outcome cannot be stored."""
    if status_code is not None and status_code < 500:
        await _write_delivery_outcome(session, settlement_id, DELIVERY_DELIVERED, None, status_code)
    else:
        failure = FAILURE_CONNECT_ERROR if status_code is None else FAILURE_UPSTREAM_5XX
        await _write_delivery_outcome(session, settlement_id, DELIVERY_FAILED, failure, status_code)


async def _record_upstream_failure(
    session: AsyncSession, settlement_id: uuid.UUID, failure: str, status_code: int | None
) -> None:
    """No relayable answer (connection error, timeout, oversized body). Raises DeliveryOutcomeError."""
    await _write_delivery_outcome(session, settlement_id, DELIVERY_FAILED, failure, status_code)


async def _alert_unrecorded_outcome(redis: Redis, payload: str) -> None:
    """Alert path for a delivery outcome the database refused: the dead-letter list (watched like the settlement
    dead-letter list) plus an ERROR log line. Never raises, so the buyer still gets the upstream's answer."""
    try:
        await cast(Awaitable[int], redis.lpush(DELIVERY_OUTCOME_DEAD_LETTER_KEY, payload))
    except RedisError:
        logger.error("dead-letter queue unavailable; unrecorded delivery outcome: %s", payload, exc_info=True)
        return
    logger.error("unrecorded delivery outcome pushed to %s: %s", DELIVERY_OUTCOME_DEAD_LETTER_KEY, payload)


def _settlement_payload(settlement: Settlement, endpoint_slug: str) -> str:
    """JSON snapshot of a settlement, taken before the insert so it survives a failed transaction."""
    return json.dumps(
        {
            "txId": settlement.tx_id,
            "paymentIdentifier": settlement.payment_identifier,
            "requestHash": settlement.request_hash,
            "paymentNonce": settlement.payment_nonce,
            "paymentScheme": settlement.payment_scheme,
            "k402PaymentId": settlement.k402_payment_id,
            "endpointId": str(settlement.endpoint_id),
            "endpointSlug": endpoint_slug,
            "merchantId": str(settlement.merchant_id),
            "network": settlement.network,
            "payerAddress": settlement.payer_address,
            "merchantAddress": settlement.merchant_address,
            "treasuryAddress": settlement.treasury_address,
            "amountSompi": settlement.amount_sompi,
            "merchantAmountSompi": settlement.merchant_amount_sompi,
            "platformFeeSompi": settlement.fee_amount_sompi,
            "kasUsdRate": None if settlement.kas_usd_rate is None else str(settlement.kas_usd_rate),
            "usdValueAtSettlement": (
                None if settlement.usd_value_at_settlement is None else str(settlement.usd_value_at_settlement)
            ),
            "requestMethod": settlement.request_method,
            "requestPath": settlement.request_path,
            "settledAt": settlement.settled_at.isoformat() if settlement.settled_at is not None else None,
            "recordedAt": datetime.now(UTC).isoformat(),
        },
        sort_keys=True,
    )


async def _dead_letter_settlement(redis: Redis, payload: str) -> None:
    """Persist a paid-but-unrecorded call to Redis so it can be reconciled; log it if Redis fails too."""
    try:
        await cast(Awaitable[int], redis.lpush(DEAD_LETTER_KEY, payload))
    except RedisError:
        logger.error("dead-letter queue unavailable; unrecorded settlement payload: %s", payload, exc_info=True)
        return
    logger.error("unrecorded settlement pushed to %s: %s", DEAD_LETTER_KEY, payload)


def _locked_quote_rate(required: PaymentRequired) -> Decimal | None:
    """The KAS/USD rate locked into a USD-priced challenge, if any."""
    if required.extra is None or required.extra.kasUsdRate is None:
        return None
    try:
        rate = Decimal(required.extra.kasUsdRate)
    except Exception:
        return None
    return rate if rate.is_finite() and rate > 0 else None


def _parse_locked_rate(value: object) -> Decimal | None:
    """A stored KAS/USD rate string as a positive finite Decimal, else None."""
    if not isinstance(value, str):
        return None
    try:
        rate = Decimal(value)
    except Exception:
        return None
    return rate if rate.is_finite() and rate > 0 else None


async def _lookup_rate(oracle: RateProvider, terms: "SettlementTerms") -> Decimal | None:
    """The rate locked into the paid quote (USD-priced endpoints), else the live oracle rate, else None."""
    if terms.locked_rate is not None:
        return terms.locked_rate
    try:
        return await oracle.get_rate()
    except Exception:
        logger.exception("KAS/USD rate unavailable; settlement will be stored without a USD value")
        return None


@dataclass(frozen=True)
class SettlementTerms:
    """What a settlement row needs from the paid offer, whichever binding (v1 or k402) it came through."""

    scheme: PaymentScheme
    network: str
    treasury_address: str | None  # None for kaspa-exact-v2: no treasury output
    nonce: str | None  # None for kaspa-exact-v2: bound by payment identifier and request hash instead
    k402_payment_id: str | None
    consume_key: str | None  # Redis key of the offer, consumed after the settlement is stored
    locked_rate: Decimal | None  # KAS/USD rate locked into a USD-priced quote, used for the settlement's USD value
    payment_identifier: str | None = None
    request_hash: str | None = None
    private_hd_index: int | None = None  # kasgate-private-402-v1: the per-session index whose address output 0 paid

    @classmethod
    def for_v1(cls, required: PaymentRequired, private_hd: DerivedAddress | None = None) -> "SettlementTerms":
        return cls(
            scheme=SCHEME_V1,
            network=required.network,
            treasury_address=required.platformFee.feeTo,
            nonce=required.nonce,
            k402_payment_id=None,
            consume_key=nonce_key(required.nonce),
            locked_rate=_locked_quote_rate(required),
            private_hd_index=None if private_hd is None else private_hd.index,
        )

    @classmethod
    def for_exact_v2(
        cls,
        checked: ExactV2Verification,
        locked_rate: Decimal | None,
        private_hd: DerivedAddress | None = None,
        offer_key: str | None = None,
    ) -> "SettlementTerms":
        # A non-private exact offer is NOT consumed: a KAS-priced offer is shared by every 402 at that price, and the
        # unique payment identifier, txId and request hash already make each settlement single-use. A Private 402
        # offer is unique per 402 (its derived payTo is in the hash), so it IS consumed: repeat payments must not
        # reuse its derived address.
        return cls(
            scheme=SCHEME_EXACT_V2,
            network=get_settings().kaspa_network,
            treasury_address=None,
            nonce=None,
            k402_payment_id=None,
            consume_key=offer_key if private_hd is not None else None,
            locked_rate=locked_rate,
            payment_identifier=checked.payment_identifier,
            request_hash=checked.request_hash,
            private_hd_index=None if private_hd is None else private_hd.index,
        )

    @classmethod
    def for_k402(cls, stored: "StoredK402Offer") -> "SettlementTerms":
        return cls(
            scheme=SCHEME_K402,
            network=get_settings().kaspa_network,
            treasury_address=stored.offer.facilitator_fee.to,
            nonce=stored.nonce,
            k402_payment_id=stored.offer.payment_id,
            consume_key=k402_offer_key(stored.offer.payment_id),
            locked_rate=stored.locked_rate,
            private_hd_index=None if stored.private_hd is None else stored.private_hd.index,
        )


def _new_settlement(
    endpoint: Endpoint,
    merchant_address: str,
    terms: SettlementTerms,
    verified: VerifiedPaymentLike,
    rate: Decimal | None,
    request: Request,
) -> Settlement:
    now = datetime.now(UTC)
    return Settlement(
        id=uuid.uuid4(),
        tx_id=verified.tx_id,
        endpoint_id=endpoint.id,
        merchant_id=endpoint.merchant_id,
        network=terms.network,
        payment_scheme=terms.scheme,
        payer_address=verified.payer_address,
        merchant_address=merchant_address,
        treasury_address=terms.treasury_address,
        amount_sompi=verified.total_sompi,
        merchant_amount_sompi=verified.merchant_sompi,
        fee_amount_sompi=verified.fee_sompi,
        kas_usd_rate=rate,
        usd_value_at_settlement=usd_value(verified.total_sompi, rate) if rate is not None else None,
        status=SettlementStatus.SETTLED,
        request_method=request.method,
        request_path=request.url.path,
        payment_nonce=terms.nonce,
        k402_payment_id=terms.k402_payment_id,
        payment_identifier=terms.payment_identifier,
        request_hash=terms.request_hash,
        private_hd_index=terms.private_hd_index,
        delivery_attempts=1,
        created_at=now,
        settled_at=now,
    )


# ---------------------------------------------------------------- payment challenges (nonces)


async def quote_endpoint_price(endpoint: Endpoint, oracle: RateProvider) -> tuple[int, PaymentRequiredExtra | None]:
    """The sompi amount to lock into a challenge, plus USD quote metadata when the endpoint is priced in USD.

    Raises OracleUnavailableError when a USD price cannot be converted because the oracle is down or stale.
    Raises ValueError when the converted (or fixed) amount cannot be split into valid outputs.
    """
    if endpoint.price_currency is PriceCurrency.KAS:
        if endpoint.price_sompi is None:
            raise ValueError("KAS-priced endpoint is missing price_sompi")
        return endpoint.price_sompi, None
    if endpoint.price_usd_micros is None:
        raise ValueError("USD-priced endpoint is missing price_usd_micros")
    try:
        rate = await oracle.get_rate()
    except OracleUnavailableError:
        raise
    except Exception as exc:
        raise OracleUnavailableError("KAS/USD rate is unavailable") from exc
    sompi = usd_micros_to_sompi(endpoint.price_usd_micros, rate)
    extra = PaymentRequiredExtra(
        kasUsdRate=format(rate, "f"),
        quotedAt=datetime.now(UTC).replace(microsecond=0),
    )
    return sompi, extra


async def issue_payment_challenge(
    redis: Redis,
    endpoint: Endpoint,
    pay_to: str,
    oracle: RateProvider,
    *,
    private_hd: DerivedAddress | None = None,
) -> PaymentRequired:
    """Mint a nonce-bound `PaymentRequired` and store it as `kasgate:nonce:{nonce}` for `payment_max_age_seconds`.

    The quoted sompi amount (and, for USD, the rate and quotedAt) is locked into the stored challenge and is never
    re-quoted at payment time. Raises ValueError when the price cannot be split, OracleUnavailableError when a USD
    price cannot be converted, and RedisError when the store is down.

    kasgate-private-402-v1: with `private_hd` the challenge pays that derived address (`pay_to` must be it) and the
    record binds the nonce to it (`privateHd`: index, address, x-only key) for the same TTL.
    """
    if private_hd is not None and pay_to != private_hd.address:
        raise ValueError("a Private 402 challenge must pay its derived address")
    price_sompi, extra = await quote_endpoint_price(endpoint, oracle)
    settings = get_settings()
    expires_at = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=settings.payment_max_age_seconds)
    required = PaymentRequired.for_endpoint(
        price_sompi,
        pay_to,
        new_payment_nonce(),
        expires_at,
        extra=extra,
        fee_bps=endpoint_x402_fee_bps(endpoint.agent_roles),
    )
    required = required.model_copy(update={"maxTimeoutSeconds": settings.payment_max_age_seconds})
    document: dict[str, object] = {
        "slug": endpoint.slug,
        "required": required.model_dump(mode="json", exclude_none=True),
    }
    if private_hd is not None:
        document["privateHd"] = private_hd.record()
    record = json.dumps(document, sort_keys=True)
    await redis.set(nonce_key(required.nonce), record, ex=settings.payment_max_age_seconds)
    return required


@dataclass(frozen=True)
class StoredK402Offer:
    slug: str
    nonce: str  # internal settlement nonce, never sent to the client
    offer: K402UtxoOffer
    locked_rate: Decimal | None
    private_hd: DerivedAddress | None = None


async def issue_payment_offers(
    redis: Redis,
    endpoint: Endpoint,
    pay_to: str,
    oracle: RateProvider,
    *,
    private_hd: DerivedAddress | None = None,
) -> tuple[PaymentRequired, K402UtxoOffer]:
    """The v1 challenge plus a k402 `kaspa-utxo` offer for the same endpoint, both valid for `payment_max_age_seconds`.

    The offer is built from the v1 challenge's LOCKED total (`required.amount`: for a USD-priced endpoint the same
    single oracle quote, ceil conversion and 0.6 KAS floor) plus the k402 amount tag, and stores the same locked rate.
    It is stored as `kasgate:k402:{payment_id}` with its own internal settlement nonce, so paying the v1 challenge
    and the k402 offer are independent payments. Raises like `issue_payment_challenge` (OracleUnavailableError before
    anything is stored, so a failed USD quote yields no offer at all).
    """
    settings = get_settings()
    required = await issue_payment_challenge(redis, endpoint, pay_to, oracle, private_hd=private_hd)
    offer = K402UtxoOffer.for_endpoint(
        int(required.amount),
        pay_to,
        new_k402_payment_id(),
        required.expiresAt,
        tag_sompi=new_k402_tag(),
        description=endpoint.name,
        fee_bps=endpoint_x402_fee_bps(endpoint.agent_roles),
    )
    document: dict[str, object] = {
        "slug": endpoint.slug,
        "nonce": new_payment_nonce(),
        "offer": offer.model_dump(mode="json"),
        "kasUsdRate": required.extra.kasUsdRate if required.extra is not None else None,
    }
    if private_hd is not None:
        document["privateHd"] = private_hd.record()
    record = json.dumps(document, sort_keys=True)
    await redis.set(k402_offer_key(offer.payment_id), record, ex=settings.payment_max_age_seconds)
    return required, offer


@dataclass(frozen=True)
class StoredExactOffer:
    slug: str
    requirement: ExactV2Requirements
    locked_rate: Decimal | None
    private_hd: DerivedAddress | None = None


async def issue_exact_offer(
    redis: Redis, endpoint: Endpoint, required: PaymentRequired, *, private_hd: DerivedAddress | None = None
) -> ExactV2Requirements | None:
    """The kaspa-exact-v2 entry for a freshly minted v1 challenge, stored for `payment_max_age_seconds`.

    `amount` is the v1 challenge's LOCKED total (`required.amount`; USD endpoints: the same oracle quote), paid in full
    to the merchant: no platform fee on this binding. Stored as `kasgate:exact:{slug}:{paymentRequirementsHash}` with
    the locked rate, because a client returns `accepted` verbatim and a USD amount cannot be re-quoted at payment
    time. Returns None when the amount is below the v2 merchant-output minimum. Raises RedisError.
    """
    settings = get_settings()
    try:
        requirement = ExactV2Requirements.for_merchant(
            network=settings.kaspa_network,
            amount_sompi=int(required.amount),
            pay_to=required.payTo,
            max_timeout_seconds=settings.payment_max_age_seconds,
        )
    except ValueError:
        return None
    document: dict[str, object] = {
        "slug": endpoint.slug,
        "requirement": requirement.wire(),
        "kasUsdRate": required.extra.kasUsdRate if required.extra is not None else None,
    }
    if private_hd is not None:
        document["privateHd"] = private_hd.record()
    record = canonical_json(document)
    key = exact_offer_key(endpoint.slug, payment_requirements_hash(requirement))
    await redis.set(key, record, ex=settings.payment_max_age_seconds)
    return requirement


async def _load_exact_offer(redis: Redis, slug: str, accepted: ExactV2Requirements) -> StoredExactOffer | None:
    """The stored offer matching the client's `accepted` for this slug, or None when missing, expired or unreadable."""
    raw = await redis.get(exact_offer_key(slug, payment_requirements_hash(accepted)))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        requirement = ExactV2Requirements.model_validate(data["requirement"])
        stored_slug, raw_rate = data["slug"], data.get("kasUsdRate")
        private_hd = _stored_private_hd(data)
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.error("stored kaspa-exact-v2 offer for %s is unreadable", slug, exc_info=True)
        return None
    locked_rate = _parse_locked_rate(raw_rate)
    if stored_slug != slug or requirement != accepted or (raw_rate is not None and locked_rate is None):
        return None
    return StoredExactOffer(slug=slug, requirement=requirement, locked_rate=locked_rate, private_hd=private_hd)


async def _load_k402_offer(redis: Redis, payment_id: str) -> StoredK402Offer | None:
    """The offer stored for `payment_id`, or None when it is missing, expired or unreadable."""
    raw = await redis.get(k402_offer_key(payment_id))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        slug, nonce = data["slug"], data["nonce"]
        offer = K402UtxoOffer.model_validate(data["offer"])
        raw_rate = data.get("kasUsdRate")
        private_hd = _stored_private_hd(data)
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.error("stored k402 offer %s is unreadable", payment_id, exc_info=True)
        return None
    if (
        not isinstance(slug, str)
        or not isinstance(nonce, str)
        or re.fullmatch(NONCE_RE, nonce) is None
        or offer.payment_id != payment_id
        or offer.expires <= int(datetime.now(UTC).timestamp())
    ):
        return None
    locked_rate = _parse_locked_rate(raw_rate)
    if raw_rate is not None and locked_rate is None:
        logger.error("stored k402 offer %s has an unreadable locked rate", payment_id)
        return None
    return StoredK402Offer(slug=slug, nonce=nonce, offer=offer, locked_rate=locked_rate, private_hd=private_hd)


def _stored_private_hd(data: object) -> DerivedAddress | None:
    """The `privateHd` binding of a stored nonce or offer record, None when it has none. Raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("stored record is not an object")
    if "privateHd" not in data:
        return None
    return DerivedAddress.from_record(data["privateHd"])


@dataclass(frozen=True)
class StoredChallenge:
    slug: str
    required: PaymentRequired
    private_hd: DerivedAddress | None  # kasgate-private-402-v1: the derived address this nonce is bound to


class FeeRateMismatchError(Exception):
    """A stored payment quote advertises a fee rate that its endpoint does not accept."""


async def _load_challenge(redis: Redis, nonce: str, *, expected_fee_bps: int = 100) -> StoredChallenge | None:
    """The challenge stored for `nonce`, or None when it is missing, expired or unreadable."""
    raw = await redis.get(nonce_key(nonce))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        slug = data["slug"]
        required = PaymentRequired.model_validate(data["required"])
        private_hd = _stored_private_hd(data)
    except (ValueError, KeyError, TypeError):
        logger.error("stored challenge for nonce %s is unreadable", nonce, exc_info=True)
        return None
    if required.fee_version != 2:
        return None
    if not isinstance(slug, str) or required.nonce != nonce or required.expiresAt <= datetime.now(UTC):
        return None
    # Standard endpoints use 100 bps; only the KasRelay endpoint caller expects a different rate.
    if required.extra is None or required.extra.feeBps != expected_fee_bps:
        raise FeeRateMismatchError
    return StoredChallenge(slug=slug, required=required, private_hd=private_hd)


def _private_binding_error(
    endpoint: Endpoint, private_hd: DerivedAddress | None, pay_to: str, *, allow_unbound: bool = False
) -> str | None:
    """kasgate-private-402-v1 settlement rule: output 0 must pay the address bound to the nonce or offer.

    The engine checks output 0 against the stored `payTo`; this checks that the stored `payTo` IS the bound derived
    address, and that an endpoint that issues derived addresses never settles an offer without one (for example an
    offer minted with the static address before Private 402 was enabled). v1 and exact-v2 offers are refused before
    anything is submitted. A k402 buyer has already broadcast its payment to the offer's static address, so k402
    passes `allow_unbound` and such a payment is settled with no private index. None when the offer may be settled.
    """
    if private_hd is None:
        if uses_derived_addresses(endpoint) and not allow_unbound:
            return "this payment offer is not bound to a Private 402 receive address; pay the fresh challenge"
        return None
    if private_hd.address != pay_to:
        return "this payment offer does not pay its bound Private 402 receive address; pay the fresh challenge"
    return None


def _limit_error(exc: HTTPException) -> JSONResponse:
    return _error(
        exc.status_code,
        "rate_limited" if exc.status_code == 429 else "service_unavailable",
        str(exc.detail),
        headers=dict(exc.headers or {}),
    )


async def _challenge_error(
    request: Request,
    redis: Redis,
    endpoint: Endpoint,
    merchant_address: str,
    oracle: RateProvider,
    error: str,
    message: str,
    *,
    limited: bool = True,
) -> JSONResponse:
    """A 402 carrying a FRESH `PAYMENT-REQUIRED` (new nonce) and a fresh k402 offer in the body.

    Every new challenge costs one unpaid-rate-limit hit.
    """
    if limited:
        try:
            await enforce_rate_limit(redis, RATE_LIMIT_UNPAID_PROXY, rate_limit_subject(request))
        except HTTPException as exc:
            return _limit_error(exc)
    private_hd: DerivedAddress | None = None
    pay_to = merchant_address
    if uses_derived_addresses(endpoint):
        # kasgate-private-402-v1: every on-chain 402 of a private endpoint pays a fresh derived address.
        slug = endpoint.slug  # read before allocating: a failed allocation rolls the session back
        try:
            private_hd = await allocate_derived_address(endpoint)
        except PrivateAddressError as exc:
            logger.warning("no derived address for %s: %s", slug, exc.error)
            return _error(503, exc.error, exc.message, headers={"Retry-After": "5"})
        pay_to = private_hd.address
    try:
        required, offer = await issue_payment_offers(redis, endpoint, pay_to, oracle, private_hd=private_hd)
        exact = await issue_exact_offer(redis, endpoint, required, private_hd=private_hd)
    except OracleUnavailableError as exc:
        logger.warning("USD price unavailable for %s: %s", endpoint.slug, exc)
        return _error(503, "price_unavailable", "KAS/USD price is temporarily unavailable")
    except ValueError as exc:
        logger.error("endpoint %s cannot be priced: %s", endpoint.slug, exc)
        return _error(503, "service_unavailable", "endpoint price is not currently payable")
    except RedisError:
        logger.exception("payment challenge store unavailable")
        return _error(503, "service_unavailable", "payment challenges are temporarily unavailable")
    kasrelay_meta = build_kasrelay_challenge_metadata(endpoint, required)
    bazaar_candidates = header_bazaar_candidates(
        endpoint,
        request.method,
        path=_bazaar_template(endpoint, request),
        subpath=_bazaar_is_subpath(request, endpoint),
    )
    envelope = PaymentRequiredEnvelope.build(
        required,
        exact,
        resource_url=resource_url(request),
        description=(header_text(endpoint.name, HEADER_NAME_CHARS) or None) if endpoint.name else None,
        error=error,
        private402=private402_metadata(endpoint),
        kasrelay=kasrelay_meta,
        bazaar=bazaar_candidates[0],
    )
    for candidate in bazaar_candidates[1:]:
        if len(envelope.to_header()) < PAYMENT_REQUIRED_HEADER_LIMIT or envelope.extensions is None:
            break
        envelope = envelope.model_copy(
            update={"extensions": envelope.extensions.model_copy(update={"bazaar": candidate})}
        )
    if len(envelope.to_header()) >= PAYMENT_REQUIRED_HEADER_LIMIT and envelope.resource.description:
        envelope = envelope.model_copy(
            update={
                "resource": envelope.resource.model_copy(
                    update={"description": header_text(envelope.resource.description, 40)}
                )
            }
        )
    response = _error(
        402,
        error,
        message,
        required=required,
        offer=offer,
        exact=exact,
        envelope=envelope,
        channel=channel_offer_for(endpoint),
        kasrelay=kasrelay_meta,
    )
    try:
        body = await _read_body(request)
    except RequestRejectedError:
        body = b""
    try:
        charge_www = await issue_mpp_charge_header(redis, request, endpoint, required, offer, body)
        session_www = await issue_mpp_session_header(
            redis, request, endpoint, merchant_address, int(required.amount), body
        )
    except RedisError:
        logger.exception("MPP challenge store unavailable")
        return _error(503, "service_unavailable", "payment challenges are temporarily unavailable")
    response.headers.append(HEADER_WWW_AUTHENTICATE, charge_www)
    response.headers.append(HEADER_WWW_AUTHENTICATE, session_www)
    return response


def _verification_failure(exc: PaymentVerificationError, required: PaymentRequired) -> JSONResponse:
    if isinstance(exc, RpcUnavailableError):
        logger.warning("payment not settled, node unavailable: %s", exc.message)
        return _error(503, "rpc_unavailable", exc.message, headers={"Retry-After": "5"})
    if exc.code == "payment_replayed":
        return _error(409, "payment_replayed", exc.message)
    if exc.code == "quorum_disagreement":
        # An independent pinned node reports different outputs: refused at once, not retryable.
        return _error(409, "quorum_disagreement", exc.message)
    return _error(402, exc.code if exc.code in _VERIFICATION_CODES else "tx_rejected", exc.message, required=required)


# ---------------------------------------------------------------- delivery & redelivery


async def _forward_and_record(
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    method: str,
    prepared: PreparedUpstream,
    settlement_id: uuid.UUID,
    tx_id: str,
    payment_response: str,
) -> Response:
    """Call the upstream for a settled payment, record the delivery outcome and credit a final failure (v2.14).

    The settlement is already `pending` (written with it, or by the redelivery claim). A credit is only attempted
    after the `failed` outcome was stored; if the store fails the outcome is dead-lettered and nothing is credited.
    """
    try:
        result = await _call_upstream(client, method, prepared)
    except UpstreamFailedError as exc:
        logger.warning("upstream failure for settled tx %s: %s", tx_id, exc)
        headers = {HEADER_PAYMENT_RESPONSE: payment_response}
        try:
            await _record_upstream_failure(session, settlement_id, exc.failure, exc.status_code)
        except DeliveryOutcomeError as err:
            await _alert_unrecorded_outcome(redis, err.payload)
        else:
            credit = await credit_if_exhausted(session, settlement_id)
            receipt = None if credit is None else credit.receipt()
            if receipt is not None:
                headers[HEADER_FAILED_DELIVERY_CREDIT] = receipt.to_header()
        if exc.failure == FAILURE_OVERSIZED:
            return _error(
                502,
                "upstream_response_too_large",
                "the upstream answered with a body larger than the gateway relays",
                headers=headers,
            )
        return _error(502, "upstream_error", "the upstream API did not return a response", headers=headers)
    recorded = True
    try:
        await _record_upstream_status(session, settlement_id, result.status_code)
    except DeliveryOutcomeError as err:
        recorded = False
        await _alert_unrecorded_outcome(redis, err.payload)
    response = _relay(result, payment_response)
    if recorded and result.status_code >= 500:
        credit = await credit_if_exhausted(session, settlement_id)
        receipt = None if credit is None else credit.receipt()
        if receipt is not None:
            response.headers[HEADER_FAILED_DELIVERY_CREDIT] = receipt.to_header()
    return response


def _redelivery_allowed(
    settings: Settings,
    settlement: Settlement,
    signature: PaymentSignature,
    endpoint: Endpoint,
    request: Request,
) -> bool:
    """CONTRACT v2: same txId + nonce + slug, no upstream result or a 5xx, inside the window, below the attempt cap.

    The payer, method and path must also match the original paid call: a txId and its nonce are public on-chain, so
    these checks stop a bystander from replaying someone else's payment against a different resource.
    """
    return (
        settlement.payment_scheme == SCHEME_V1
        and settlement.tx_id == signature.txId
        and settlement.payment_nonce == signature.nonce
        and settlement.payer_address == signature.payerAddress
        and _redelivery_window_open(settings, settlement, endpoint, request)
    )


def _k402_redelivery_allowed(
    settings: Settings, settlement: Settlement, payment: K402PaymentHeader, endpoint: Endpoint, request: Request
) -> bool:
    """k402: same txId + payment_id + slug + method + path, under the same window and attempt cap as v1.

    k402 proves no payer, so the `payment_id` (sent only to the client that asked for the offer) stands in for it.
    """
    return (
        settlement.payment_scheme == SCHEME_K402
        and settlement.tx_id == payment.tx_id
        and settlement.k402_payment_id == payment.payment_id
        and _redelivery_window_open(settings, settlement, endpoint, request)
    )


def _redelivery_window_open(settings: Settings, settlement: Settlement, endpoint: Endpoint, request: Request) -> bool:
    if settlement.status != SettlementStatus.SETTLED or settlement.settled_at is None:
        return False
    age = datetime.now(UTC) - settlement.settled_at
    return (
        settlement.endpoint_id == endpoint.id
        and settlement.request_method == request.method
        and settlement.request_path == request.url.path
        and (settlement.upstream_status_code is None or settlement.upstream_status_code >= 500)
        and age < timedelta(seconds=settings.redelivery_window_seconds)
        and settlement.delivery_attempts < settings.redelivery_max_attempts
    )


async def _claim_redelivery(
    session: AsyncSession, settlement_id: uuid.UUID, max_attempts: int, window_seconds: int
) -> bool:
    """Atomically count one more delivery and mark it `pending`; False when the attempt cap, the window (checked on
    the database clock, like the credit sweep) or a credit already closed redelivery."""
    result = await session.execute(
        update(Settlement)
        .where(
            Settlement.id == settlement_id,
            Settlement.status == SettlementStatus.SETTLED,
            Settlement.delivery_attempts < max_attempts,
            or_(Settlement.upstream_status_code.is_(None), Settlement.upstream_status_code >= 500),
            Settlement.settled_at > func.now() - timedelta(seconds=window_seconds),
            # A failed delivery that was already credited to prepaid can never be delivered as well. The outcome
            # check is on the row itself, so it is re-evaluated after a concurrent credit's row lock is released.
            Settlement.delivery_outcome.is_distinct_from(DELIVERY_CREDITED),
            ~exists().where(PrepaidLedgerEntry.settlement_id == Settlement.id),
        )
        .values(
            delivery_attempts=Settlement.delivery_attempts + 1, delivery_outcome=DELIVERY_PENDING, delivery_failure=None
        )
        .returning(Settlement.id)
    )
    claimed = result.scalar_one_or_none() is not None
    await session.commit()
    return claimed


async def _redeliver(
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    settlement: Settlement,
    method: str,
    prepared: PreparedUpstream,
    payment_response: str | None = None,
) -> Response:
    settings = get_settings()
    tx_id = settlement.tx_id
    prepared = _with_private_index(prepared, settlement.private_hd_index)
    try:
        idle = await redis.set(delivery_lock_key(tx_id), "1", nx=True, ex=_delivery_lock_ttl())
    except RedisError:
        logger.exception("delivery marker unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    if not idle:
        return _error(409, "payment_replayed", "this transaction is already being delivered")
    try:
        try:
            claimed = await _claim_redelivery(
                session, settlement.id, settings.redelivery_max_attempts, settings.redelivery_window_seconds
            )
        except SQLAlchemyError:
            await session.rollback()
            logger.exception("redelivery claim failed")
            return _error(503, "service_unavailable", "settlement store is temporarily unavailable")
        if not claimed:
            return _error(409, "payment_replayed", "this transaction was already used")
        if payment_response is None:
            usd = settlement.usd_value_at_settlement if settlement.usd_value_at_settlement is not None else Decimal(0)
            payment_response = _payment_response_header(tx_id, usd)
        return await _forward_and_record(
            session, redis, client, method, prepared, settlement.id, tx_id, payment_response
        )
    finally:
        await _drop_delivery_lock(redis, tx_id)


async def _find_settlement(session: AsyncSession, tx_id: str, nonce: str) -> Settlement | None:
    """The settlement that already uses this txId or this nonce (the txId match wins when both exist)."""
    rows = (
        (
            await session.execute(
                select(Settlement).where(or_(Settlement.tx_id == tx_id, Settlement.payment_nonce == nonce))
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if row.tx_id == tx_id:
            return row
    return rows[0] if rows else None


async def _find_k402_settlement(session: AsyncSession, tx_id: str, payment_id: str) -> Settlement | None:
    """The settlement that already uses this txId (through either binding) or this k402 payment_id."""
    rows = (
        (
            await session.execute(
                select(Settlement).where(or_(Settlement.tx_id == tx_id, Settlement.k402_payment_id == payment_id))
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if row.tx_id == tx_id:
            return row
    return rows[0] if rows else None


async def _settle_and_deliver(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    terms: SettlementTerms,
    verified: VerifiedPaymentLike,
    method: str,
    prepared: PreparedUpstream,
    payment_response: Callable[[Settlement], str] | None = None,
) -> Response:
    tx_id = verified.tx_id
    rate = await _lookup_rate(oracle, terms)
    settlement = _new_settlement(endpoint, merchant_address, terms, verified, rate, request)
    # CONTRACT v2.14: the delivery is `pending` from the moment the settlement exists, before the upstream call.
    settlement.delivery_outcome = DELIVERY_PENDING
    settlement_id = settlement.id
    unrecorded_payload = _settlement_payload(settlement, endpoint.slug)
    try:
        # CONTRACT v2.14: stamp the merchant's failed-delivery credit policy as of settle time.
        settlement.failed_delivery_credit_policy = await credit_policy_for(session, endpoint.merchant_id)
        session.add(settlement)
        await session.flush()
        # CONTRACT v2.12: the payment.settled outbox event commits with the settlement, in a savepoint that can
        # never fail this transaction (enqueue_event swallows and logs its own errors).
        await enqueue_event(
            session,
            merchant_id=endpoint.merchant_id,
            event_type="payment.settled",
            data=settlement_event_data(settlement, endpoint.slug),
            source_id=str(settlement_id),
        )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        logger.error("tx %s (nonce %s) conflicts with an existing settlement", tx_id, terms.nonce, exc_info=True)
        return _error(409, "payment_replayed", "this transaction or payment nonce was already used")
    except SQLAlchemyError:
        await session.rollback()
        logger.error("tx %s was accepted by the node but its settlement could not be stored", tx_id, exc_info=True)
        await _dead_letter_settlement(redis, unrecorded_payload)
        return _error(503, "service_unavailable", "payment was accepted but could not be recorded; contact support")

    if terms.consume_key is not None:
        try:
            await redis.getdel(terms.consume_key)
        except RedisError:
            logger.warning("could not consume %s; the settlement's unique keys still block reuse", terms.consume_key)

    if payment_response is not None:
        header = payment_response(settlement)
    else:
        usd = settlement.usd_value_at_settlement if settlement.usd_value_at_settlement is not None else Decimal(0)
        header = _payment_response_header(tx_id, usd)
    return await _forward_and_record(session, redis, client, method, prepared, settlement_id, tx_id, header)


# ---------------------------------------------------------------- KasRelay challenge & idempotency (Wave 4)

HEADER_IDEMPOTENCY_KEY: Final = "Idempotency-Key"
HEADER_IDEMPOTENT_REPLAY: Final = "X-KasGate-Idempotent-Replay"
_IDEMPOTENCY_KEY_RE: Final = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_KASRELAY_IDEMP_TTL_SECONDS: Final = 86_400
_KASRELAY_IDEMP_LOCK_TTL_SECONDS: Final = 60
_KASRELAY_IDEMP_WAIT_SECONDS: Final = 3.0
_COMPARE_AND_DELETE_LUA: Final = (
    'if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) else return 0 end'
)
_IDEMP_SKIP_HEADERS: Final[frozenset[str]] = frozenset({"content-length", "date", "server", "transfer-encoding"})


def build_kasrelay_challenge_metadata(
    endpoint: Endpoint,
    required: PaymentRequired,
) -> KasRelayChallengeMetadata | None:
    """Enriched 402 challenge metadata for `kaspa-node` KasRelay endpoints; None for non-KasRelay endpoints."""
    if not is_kasrelay_endpoint(endpoint.agent_roles):
        return None
    unit_price = int(required.amount)
    ttl_seconds = max(1, get_settings().payment_max_age_seconds)
    return KasRelayChallengeMetadata(
        unit_price_sompi=unit_price,
        settlement_route=kasrelay_settlement_route(unit_price, prepaid_only=endpoint.prepaid_only),
        nonce=required.nonce,
        ttl_seconds=ttl_seconds,
        operator_share_sompi=required.merchant_amount_sompi,
        platform_fee_sompi=required.fee_amount_sompi,
        fee_bps=required.fee_bps,
    )


def _kasrelay_idemp_scope(slug: str, idempotency_key: str, identity: str) -> str:
    """Digest of slug + Idempotency-Key + the authenticated payer/payment identity.

    Binding the identity means one buyer's Idempotency-Key can never address another buyer's cached outcome, and the
    raw key / identity are not stored in Redis key names.
    """
    return hashlib.sha256(f"{slug}\x00{idempotency_key}\x00{identity}".encode()).hexdigest()


def _kasrelay_idemp_lock_key(slug: str, idempotency_key: str, identity: str) -> str:
    return f"kasgate:kasrelay:idemp:lock:{_kasrelay_idemp_scope(slug, idempotency_key, identity)}"


def _kasrelay_idemp_result_key(slug: str, idempotency_key: str, identity: str) -> str:
    return f"kasgate:kasrelay:idemp:res:{_kasrelay_idemp_scope(slug, idempotency_key, identity)}"


def _kasrelay_forwarded_request_headers(request: Request) -> list[list[str]]:
    """Normalized request headers that reach the upstream (same drop rules as build_upstream_headers), sorted."""
    incoming = [(name.decode("latin-1"), value.decode("latin-1")) for name, value in request.headers.raw]
    connection_tokens = {
        token.strip().lower()
        for name, value in incoming
        if name.lower() == "connection"
        for token in value.split(",")
        if token.strip()
    }
    return sorted(
        [name.lower(), value]
        for name, value in incoming
        if name.lower() not in _DROPPED_REQUEST_HEADERS
        and name.lower() not in connection_tokens
        and name.lower() != HEADER_IDEMPOTENCY_KEY.lower()
        and not (name.lower() == "authorization" and is_mpp_authorization_header(value))
    )


def _kasrelay_idemp_request_hash(
    slug: str, method: str, target: str, body_sha256: str, forwarded_headers: list[list[str]]
) -> str:
    canonical = json.dumps(
        {
            "slug": slug,
            "method": method.upper(),
            "target": target,
            "body_sha256": body_sha256,
            "headers": forwarded_headers,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _kasrelay_prepaid_auth_key(nonce: str) -> str:
    return f"kasgate:kasrelay:idemp:prepaid-auth:{nonce}"


def _kasrelay_mpp_auth_key(challenge_id: str) -> str:
    return f"kasgate:kasrelay:idemp:mpp-auth:{challenge_id}"


def _verify_kaspa_message(message: str, signature: str, public_key: str) -> bool:
    try:
        return bool(verify_message(message, signature, PublicKey(public_key)))
    except Exception:
        return False


async def _kasrelay_snapshot_prepaid_auth(redis: Redis, request: Request, nonce: str) -> None:
    """Keep the verified prepaid debit challenge for the idempotency TTL so a same-payer retry can re-prove the
    debit signature after the live challenge was consumed. Best effort: a failure only disables later replays."""
    if not getattr(request.state, "is_kasrelay", False):
        return
    try:
        raw = await redis.get(prepaid_challenge_key(nonce))
        if raw is not None:
            await redis.set(_kasrelay_prepaid_auth_key(nonce), raw, ex=_KASRELAY_IDEMP_TTL_SECONDS)
    except RedisError:
        logger.warning("could not keep the KasRelay prepaid auth snapshot for nonce %s", nonce)


async def _kasrelay_snapshot_mpp_auth(redis: Redis, request: Request, challenge_id: str) -> None:
    """Keep the MPP challenge (it carries the v1 nonce the rawTx payer signature binds) for idempotent retries."""
    if not getattr(request.state, "is_kasrelay", False):
        return
    try:
        raw = await redis.get(mpp_challenge_key(challenge_id))
        if raw is not None:
            await redis.set(_kasrelay_mpp_auth_key(challenge_id), raw, ex=_KASRELAY_IDEMP_TTL_SECONDS)
    except RedisError:
        logger.warning("could not keep the KasRelay MPP auth snapshot for challenge %s", challenge_id)


async def _kasrelay_prepaid_identity(redis: Redis, nonce: str, signature: str) -> str | None:
    """prepaid:<payer pubkey> when signature is the payer's signature over this debit challenge, else None."""
    raw = await redis.get(prepaid_challenge_key(nonce))
    if raw is None:
        raw = await redis.get(_kasrelay_prepaid_auth_key(nonce))
    if raw is None:
        return None
    try:
        stored = StoredPrepaidChallenge.from_json(raw)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None
    if payer_public_key(stored.payer_address) != stored.payer_public_key:
        return None
    if not verify_prepaid_signature(stored.message(nonce), signature, stored.payer_public_key):
        return None
    return f"prepaid:{stored.payer_public_key}"


async def _kasrelay_channel_identity(session: AsyncSession, slug: str, header: str) -> str | None:
    try:
        voucher = decode_voucher_header(header)
    except ChannelError:
        return None
    buyer = (
        await session.execute(
            select(Channel.buyer_pubkey).where(Channel.covenant_id == voucher.covenant_id, Channel.slug == slug)
        )
    ).scalar_one_or_none()
    if buyer is None:
        return None
    network = ChannelNetwork.MAINNET if get_settings().kaspa_network == "kaspa:mainnet" else ChannelNetwork.TESTNET_10
    try:
        digest = voucher_digest(network, bytes.fromhex(voucher.covenant_id), voucher.sequence, voucher.settled_sompi)
        valid = verify_schnorr(digest, bytes.fromhex(buyer), bytes.fromhex(voucher.sig))
    except ValueError:
        return None
    return f"channel:{buyer.lower()}" if valid else None


async def _kasrelay_exact_v2_identity(
    request: Request, redis: Redis, engine: PaymentVerifier, endpoint: Endpoint, data: dict[str, object]
) -> str | None:
    try:
        payment = ExactV2PaymentPayload.model_validate(data)
    except ValidationError:
        return None
    stored = await _load_exact_offer(redis, endpoint.slug, payment.accepted)
    requirement = stored.requirement if stored is not None else payment.accepted
    try:
        body = await _read_body(request)
        request_hash = http_request_hash(
            request.method.upper(),
            resource_url(request),
            _request_body_text(body),
            payment_requirements_hash(requirement),
        )
        checked = await asyncio.to_thread(
            engine.verify_exact_v2, payment, requirement, request_hash=request_hash, check_expiry=False
        )
    except Exception:
        return None
    payer = checked.payment.payer_address
    if not payer:
        # Never scope a replay on the public txid alone.
        return None
    return f"exact-v2:{payer.lower()}"


async def _kasrelay_mpp_identity(request: Request, redis: Redis, endpoint: Endpoint, header_value: str) -> str | None:
    try:
        credential = parse_mpp_authorization(header_value)
    except MppParseError:
        return None
    challenge_id = credential.challenge.id
    from_snapshot = False
    raw = await redis.get(mpp_challenge_key(challenge_id))
    if raw is None:
        raw = await redis.get(_kasrelay_mpp_auth_key(challenge_id))
        from_snapshot = raw is not None
    if raw is None:
        return None
    try:
        stored = StoredMppChallenge.from_json(raw)
    except (ValueError, KeyError, TypeError):
        return None
    if stored is None:
        return None
    if from_snapshot:
        # The idempotency window (24 h) outlives the challenge: the snapshot only re-proves the payer, and the
        # binding checks other than expiry still apply.
        stored = replace(stored, expires_at_ts=int(datetime.now(UTC).timestamp()) + 60)
    body = await _read_body(request)
    if (
        verify_mpp_challenge_binding(
            credential, stored, endpoint_id=endpoint.id, expected_realm=gateway_realm(request), body=body
        )
        is not None
    ):
        return None
    payload = credential.payload
    if isinstance(payload, MppRawTxPayload):
        if not stored.v1_nonce:
            return None
        public_key = payer_public_key(payload.payerAddress)
        if public_key is None:
            return None
        try:
            tx_id = resolve_raw_tx_id(payload)
        except MppParseError:
            return None
        if not _verify_kaspa_message(
            payer_proof_message(stored.v1_nonce, tx_id), payload.payerSignature.lower(), public_key
        ):
            return None
        return f"payer:{public_key}"
    if isinstance(payload, MppPrepaidPayload):
        return await _kasrelay_prepaid_identity(redis, payload.nonce, payload.signature.lower())
    if isinstance(payload, MppTxidPayload):
        # The txid rail proves no payer key, and the txid is public on-chain. The challenge id is an HMAC the gateway
        # issued to the client that asked for THIS challenge (binding verified above, live or from the snapshot), so
        # it stands in for the payer: a fresh challenge presented with someone else's txid gets its own scope.
        if not stored.k402_payment_id or not stored.challenge_id or stored.challenge_id != challenge_id:
            return None
        return f"mpp-txid:{stored.challenge_id}:{payload.txid.lower()}"
    return None


async def _kasrelay_k402_identity(
    session: AsyncSession, redis: Redis, endpoint: Endpoint, payment: K402PaymentHeader
) -> str | None:
    """k402:<payment_id>:<txid> when payment_id is the server-issued offer that paid (or is paying) this txid on this
    endpoint, else None.

    k402 proves no payer key and the txid is public on-chain, so the payment_id (handed only to the client that asked
    for the offer) stands in for the payer. Before settlement the offer must still be stored for this endpoint; once
    settled (the offer is consumed) the settlement recorded for this txid must carry exactly this k402 payment_id.
    Anything else (unknown, foreign or mismatched payment_id) gets no identity and never reaches a cached outcome.
    """
    tx_id, payment_id = payment.tx_id.lower(), payment.payment_id
    if not payment_id:
        return None
    rows = (
        await session.execute(
            select(
                Settlement.tx_id, Settlement.endpoint_id, Settlement.payment_scheme, Settlement.k402_payment_id
            ).where(or_(Settlement.tx_id == tx_id, Settlement.k402_payment_id == payment_id))
        )
    ).all()
    if rows:
        for row_tx, row_endpoint, row_scheme, row_payment_id in rows:
            if (
                row_tx == tx_id
                and row_payment_id == payment_id
                and row_endpoint == endpoint.id
                and row_scheme == SCHEME_K402
            ):
                return f"k402:{payment_id}:{tx_id}"
        return None
    stored = await _load_k402_offer(redis, payment_id)
    if stored is None or stored.slug != endpoint.slug or stored.offer.payment_id != payment_id:
        return None
    return f"k402:{payment_id}:{tx_id}"


async def _kasrelay_idempotency_identity(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    engine: PaymentVerifier,
    endpoint: Endpoint,
    *,
    signature_header: str | None,
    k402_header: str | None,
    prepaid_header: str | None,
    agent_key_header: str | None = None,
    trial_header: str | None,
    channel_header: str | None,
    mpp_auth_values: list[str],
    mpp_header: str | None,
) -> str | None:
    """The authenticated payer (or, for proof-less k402 payments, payment) identity behind this request's payment
    credential, or None when the credential cannot be authenticated from what the caller presented.

    Only an authenticated identity may address a KasRelay idempotent replay; None falls through to normal dispatch,
    which answers with its own 402/4xx. Raises RedisError / SQLAlchemyError when a store is unavailable.
    """
    if trial_header is not None:
        return None
    if agent_key_header is not None:
        if (
            signature_header
            or k402_header is not None
            or prepaid_header is not None
            or channel_header is not None
            or mpp_header is not None
        ):
            return None
        return await resolve_active_agent_key_identity(session, agent_key_header)
    if mpp_header is not None:
        if len(mpp_auth_values) > 1 or signature_header or k402_header is not None or prepaid_header is not None:
            return None
        if channel_header is not None:
            return None
        return await _kasrelay_mpp_identity(request, redis, endpoint, mpp_header)
    if channel_header is not None:
        if signature_header or k402_header is not None or prepaid_header is not None:
            return None
        return await _kasrelay_channel_identity(session, endpoint.slug, channel_header)
    if prepaid_header is not None:
        if signature_header or k402_header is not None:
            return None
        try:
            debit = PrepaidDebitHeader.from_header(prepaid_header)
        except (ValidationError, ValueError):
            return None
        return await _kasrelay_prepaid_identity(redis, debit.nonce, debit.signature)
    if k402_header is not None:
        if signature_header:
            return None
        try:
            payment = K402PaymentHeader.from_header(k402_header)
        except ValueError:
            return None
        return await _kasrelay_k402_identity(session, redis, endpoint, payment)
    if signature_header:
        exact_v2_data = _exact_v2_header_data(signature_header)
        if exact_v2_data is not None:
            return await _kasrelay_exact_v2_identity(request, redis, engine, endpoint, exact_v2_data)
        try:
            signature = PaymentSignature.from_header(signature_header)
        except (ValidationError, ValueError):
            return None
        public_key = payer_public_key(signature.payerAddress)
        if public_key is None:
            return None
        if not _verify_kaspa_message(
            payer_proof_message(signature.nonce, signature.txId), signature.payerProof, public_key
        ):
            return None
        return f"payer:{public_key}"
    return None


async def _release_redis_lock(redis: Redis, lock_key: str, lock_token: str) -> None:
    """Release a Redis lock only when its value matches `lock_token` (compare-and-delete)."""
    try:
        await cast(Awaitable[Any], redis.eval(_COMPARE_AND_DELETE_LUA, 1, lock_key, lock_token))
        return
    except (NotImplementedError, AttributeError, RedisError):
        pass
    try:
        current = await redis.get(lock_key)
        current_str = current.decode("utf-8") if isinstance(current, bytes) else current
        if current_str == lock_token:
            await redis.delete(lock_key)
    except RedisError:
        logger.warning("failed to release KasRelay idempotency lock %s", lock_key)


def _decode_cached_idempotent_response(raw: str | bytes, request_hash: str) -> Response | None:
    try:
        cached = json.loads(raw)
        stored_hash = cached["request_hash"]
        status_code = int(cached["status_code"])
        body = base64.b64decode(cached["body_b64"])
        raw_headers = cached.get("headers") or []
    except (ValueError, KeyError, TypeError):
        return None
    if stored_hash != request_hash:
        return _error(
            409,
            "idempotency_conflict",
            "Idempotency-Key was already used with a different request payload",
        )
    response = Response(content=body, status_code=status_code)
    for pair in raw_headers:
        if isinstance(pair, list) and len(pair) == 2:
            name, value = str(pair[0]), str(pair[1])
            if name.lower() not in _IDEMP_SKIP_HEADERS:
                response.headers.append(name, value)
    response.headers[HEADER_IDEMPOTENT_REPLAY] = "true"
    return response


def _should_cache_kasrelay_outcome(response: Response) -> bool:
    """Cache terminal settled outcomes; never cache unpaid 402 challenges, streaming bodies, or 503 Redis errors."""
    if isinstance(response, StreamingResponse):
        return False
    if response.status_code == 402 or response.status_code == 503:
        return False
    return (
        HEADER_PAYMENT_RESPONSE in response.headers
        or HEADER_PREPAID_RECEIPT in response.headers
        or HEADER_RECEIPT in response.headers
        or HEADER_PAYMENT_RECEIPT in response.headers
        or HEADER_FAILED_DELIVERY_CREDIT in response.headers
        or (200 <= response.status_code < 300)
    )


def _encode_cached_idempotent_response(response: Response, request_hash: str) -> str:
    body = bytes(response.body)
    headers = [
        [name.decode("latin-1"), value.decode("latin-1")]
        for name, value in response.raw_headers
        if name.decode("latin-1").lower() not in _IDEMP_SKIP_HEADERS
    ]
    return json.dumps(
        {
            "request_hash": request_hash,
            "status_code": response.status_code,
            "body_b64": base64.b64encode(body).decode("ascii"),
            "headers": headers,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


# ---------------------------------------------------------------- the route


@router.api_route(f"{PROXY_PATH_PREFIX}/{{slug}}", methods=PROXIED_METHODS, include_in_schema=False)
@router.api_route(f"{PROXY_PATH_PREFIX}/{{slug}}/{{path:path}}", methods=PROXIED_METHODS, include_in_schema=False)
async def paywalled_proxy(
    request: Request,
    slug: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
    path: str = "",
) -> Response:
    response = await _paywalled_proxy(request, slug, session, redis, client, engine, oracle, path)
    if getattr(request.state, "idempotent_finalized", False):
        return response
    metadata = getattr(request.state, "private402", None)
    # Only the gateway's own 402s are decorated: a seller's 402 relayed from the upstream comes back byte for byte.
    if (
        response.status_code == 402
        and isinstance(metadata, Private402Metadata)
        and not isinstance(response, UpstreamResponse)
    ):
        response = attach_private402(response, metadata)
    finalized = await finalize_settled_response(response, request, redis, slug)
    return _finalize_mpp_receipt(finalized, request)


def _extract_mpp_reference(response: Response, intent: str) -> str | None:
    if intent == MPP_INTENT_SESSION:
        raw_prepaid = response.headers.get(HEADER_PREPAID_RECEIPT)
        if raw_prepaid is not None:
            try:
                decoded = decode_header_json(raw_prepaid, MAX_HEADER_BYTES)
                debit_id = decoded.get("debitId") if isinstance(decoded, dict) else None
                if isinstance(debit_id, str) and debit_id:
                    return debit_id
            except ValueError:
                return None
        return None
    raw_pr = response.headers.get(HEADER_PAYMENT_RESPONSE)
    if raw_pr is not None:
        try:
            decoded = decode_header_json(raw_pr, MAX_HEADER_BYTES)
            if isinstance(decoded, dict):
                ref = decoded.get("transaction") or decoded.get("txId")
                if isinstance(ref, str) and ref:
                    return ref
        except ValueError:
            return None
    return None


def _finalize_mpp_receipt(response: Response, request: Request) -> Response:
    """Attach Payment-Receipt on successful Authorization: Payment responses; never on 4xx/5xx errors."""
    if response.status_code >= 400 or not isinstance(response, UpstreamResponse):
        if HEADER_PAYMENT_RECEIPT in response.headers:
            del response.headers[HEADER_PAYMENT_RECEIPT]
        return response
    mpp_ctx = getattr(request.state, "mpp_context", None)
    if not isinstance(mpp_ctx, MppRequestContext):
        return response
    reference = _extract_mpp_reference(response, mpp_ctx.intent)
    if not reference:
        return response
    signed_receipt = getattr(request.state, "signed_receipt", None)
    receipt_dict: dict[str, Any] | None = signed_receipt if isinstance(signed_receipt, dict) else None
    response.headers[HEADER_PAYMENT_RECEIPT] = build_payment_receipt_header(
        intent=mpp_ctx.intent,
        challenge_id=mpp_ctx.challenge_id,
        reference=reference,
        network=mpp_ctx.network,
        receipt=receipt_dict,
        request=request,
    )
    return response


async def _private_checks(request: Request, endpoint: Endpoint, method: str) -> Response | None:
    """kasgate-private-402-v1 gateway checks, in contract order, before any 402 is issued or payment is read.

    Enabled check, then method check, then envelope shape check (blind: nothing is decrypted).
    """
    metadata = private402_metadata(endpoint)
    if encrypted_flag(request.headers.getlist(HEADER_ENCRYPTED)):
        if metadata is None:
            return _error(400, "private_not_enabled", "this endpoint has not enabled Private 402")
        if method in PRIVATE_UNSUPPORTED_METHODS:
            return _error(400, "private_method_unsupported", f"{method} cannot carry an encrypted request")
        try:
            body = await _read_body(request)
        except RequestRejectedError as exc:
            return _error(exc.status_code, exc.error, exc.message)
        try:
            check_envelope_shape(body, metadata.kid)
        except EnvelopeShapeError as exc:
            return _error(400, "private_envelope_invalid", str(exc))
    if metadata is not None:
        request.state.private402 = metadata
    return None


async def _paywalled_proxy(
    request: Request,
    slug: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
    path: str = "",
) -> Response:
    signature_header = request.headers.get(HEADER_PAYMENT_SIGNATURE)
    x_payment_header = request.headers.get(HEADER_X_PAYMENT)
    if signature_header is not None and x_payment_header is not None:
        return _error(
            400,
            "invalid_payment_header",
            f"send either {HEADER_PAYMENT_SIGNATURE} or {HEADER_X_PAYMENT}, not both",
        )
    if not signature_header and x_payment_header is not None:
        signature_header = x_payment_header
    k402_header = request.headers.get(HEADER_K402_PAYMENT)
    prepaid_header = request.headers.get(HEADER_PREPAID_DEBIT)
    agent_key_header = request.headers.get(HEADER_AGENT_BUDGET_KEY)
    trial_header = request.headers.get(HEADER_TRIAL_CALL)
    channel_header = request.headers.get(HEADER_CHANNEL_VOUCHER)
    # Every Authorization header is inspected, not only the first: a Bearer (or other scheme) header may precede it.
    mpp_auth_values = [
        value for value in request.headers.getlist(HEADER_AUTHORIZATION) if is_mpp_authorization_header(value)
    ]
    mpp_header = mpp_auth_values[0] if mpp_auth_values else None
    if (
        not signature_header
        and k402_header is None
        and prepaid_header is None
        and agent_key_header is None
        and trial_header is None
        and channel_header is None
        and mpp_header is None
    ):
        try:
            await enforce_rate_limit(redis, RATE_LIMIT_UNPAID_PROXY, rate_limit_subject(request))
        except HTTPException as exc:
            return _limit_error(exc)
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
        return _error(404, "endpoint_not_found", f"no active endpoint with slug '{slug}'")
    endpoint, merchant_address = row
    is_kasrelay = is_kasrelay_endpoint(endpoint.agent_roles)
    request.state.is_kasrelay = is_kasrelay
    method = request.method.upper()
    private_rejection = await _private_checks(request, endpoint, method)
    if private_rejection is not None:
        return private_rejection
    if method not in endpoint.allowed_methods:
        return _error(
            405,
            "method_not_allowed",
            f"{method} is not allowed on this endpoint",
            headers={"Allow": ", ".join(sorted(endpoint.allowed_methods))},
        )
    if is_endpoint_circuit_broken(endpoint):
        return circuit_broken_response(endpoint)
    try:
        price_pin = parse_price_pin_headers(request.headers)
    except InvalidPricePinError as exc:
        return invalid_price_pin_response(exc.message)
    if price_pin is not None:
        try:
            quoted_price_sompi, _ = await quote_endpoint_price(endpoint, oracle)
        except OracleUnavailableError:
            return _error(503, "oracle_unavailable", "price oracle is temporarily unavailable")
        if quoted_price_sompi > price_pin.max_allowed_price_sompi():
            return price_drift_exceeded_response(price_pin, quoted_price_sompi)

    has_payment = bool(
        signature_header
        or k402_header is not None
        or prepaid_header is not None
        or agent_key_header is not None
        or channel_header is not None
        or mpp_header is not None
    )
    raw_idemp_key = request.headers.get(HEADER_IDEMPOTENCY_KEY)
    if is_kasrelay and has_payment and raw_idemp_key is not None:
        idemp_key = raw_idemp_key.strip()
        if not _IDEMPOTENCY_KEY_RE.fullmatch(idemp_key):
            return _error(
                400,
                "invalid_idempotency_key",
                "Idempotency-Key must be 1..128 characters matching [A-Za-z0-9._:@/-]",
            )
        try:
            await _read_body(request)
        except RequestRejectedError as exc:
            return _error(exc.status_code, exc.error, exc.message)
        body_sha = getattr(request.state, "body_sha256", hashlib.sha256(b"").hexdigest())
        req_hash = _kasrelay_idemp_request_hash(
            slug,
            method,
            request_target(request.scope),
            str(body_sha),
            _kasrelay_forwarded_request_headers(request),
        )
        # Authenticate the payment credential BEFORE any idempotency cache read: an invalid, unauthenticated or
        # foreign credential never reaches a cached outcome, and the cache is scoped to this authenticated identity.
        identity: str | None = None
        try:
            identity = await _kasrelay_idempotency_identity(
                request,
                session,
                redis,
                engine,
                endpoint,
                signature_header=signature_header,
                k402_header=k402_header,
                prepaid_header=prepaid_header,
                agent_key_header=agent_key_header,
                trial_header=trial_header,
                channel_header=channel_header,
                mpp_auth_values=mpp_auth_values,
                mpp_header=mpp_header,
            )
        except (RedisError, SQLAlchemyError):
            logger.exception("KasRelay idempotency identity lookup failed")
            return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
        if identity is not None:
            return await _kasrelay_idempotent_dispatch(
                request,
                slug,
                session,
                redis,
                client,
                engine,
                oracle,
                endpoint,
                merchant_address,
                method,
                path,
                idemp_key=idemp_key,
                identity=identity,
                req_hash=req_hash,
                signature_header=signature_header,
                k402_header=k402_header,
                prepaid_header=prepaid_header,
                agent_key_header=agent_key_header,
                trial_header=trial_header,
                channel_header=channel_header,
                mpp_auth_values=mpp_auth_values,
                mpp_header=mpp_header,
            )

    return await _dispatch_proxy_payment(
        request,
        slug,
        session,
        redis,
        client,
        engine,
        oracle,
        endpoint,
        merchant_address,
        method,
        path,
        signature_header=signature_header,
        k402_header=k402_header,
        prepaid_header=prepaid_header,
        agent_key_header=agent_key_header,
        trial_header=trial_header,
        channel_header=channel_header,
        mpp_auth_values=mpp_auth_values,
        mpp_header=mpp_header,
    )


async def _kasrelay_idempotent_dispatch(
    request: Request,
    slug: str,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    *,
    idemp_key: str,
    identity: str,
    req_hash: str,
    signature_header: str | None,
    k402_header: str | None,
    prepaid_header: str | None,
    agent_key_header: str | None = None,
    trial_header: str | None,
    channel_header: str | None,
    mpp_auth_values: list[str],
    mpp_header: str | None,
) -> Response:
    """Idempotency lock / replay / cache for one authenticated identity (see _paywalled_proxy)."""
    result_key = _kasrelay_idemp_result_key(slug, idemp_key, identity)
    lock_key = _kasrelay_idemp_lock_key(slug, idemp_key, identity)
    try:
        existing = await redis.get(result_key)
    except RedisError:
        logger.exception("KasRelay idempotency store unavailable")
        return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
    if existing is not None:
        replay = _decode_cached_idempotent_response(existing, req_hash)
        if replay is not None:
            request.state.idempotent_finalized = True
            return replay
    lock_token = uuid.uuid4().hex
    try:
        acquired = await redis.set(lock_key, lock_token, ex=_KASRELAY_IDEMP_LOCK_TTL_SECONDS, nx=True)
    except RedisError:
        logger.exception("KasRelay idempotency lock unavailable")
        return _error(503, "service_unavailable", "idempotency lock is temporarily unavailable")
    if not acquired:
        deadline = time.monotonic() + _KASRELAY_IDEMP_WAIT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            try:
                existing = await redis.get(result_key)
            except RedisError:
                return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
            if existing is not None:
                replay = _decode_cached_idempotent_response(existing, req_hash)
                if replay is not None:
                    request.state.idempotent_finalized = True
                    return replay
        return _error(
            409,
            "idempotency_in_progress",
            "a paid request with this Idempotency-Key is currently in progress",
            headers={"Retry-After": "1"},
        )
    try:
        try:
            existing = await redis.get(result_key)
        except RedisError:
            return _error(503, "service_unavailable", "idempotency store is temporarily unavailable")
        if existing is not None:
            replay = _decode_cached_idempotent_response(existing, req_hash)
            if replay is not None:
                request.state.idempotent_finalized = True
                return replay
        inner = await _dispatch_proxy_payment(
            request,
            slug,
            session,
            redis,
            client,
            engine,
            oracle,
            endpoint,
            merchant_address,
            method,
            path,
            signature_header=signature_header,
            k402_header=k402_header,
            prepaid_header=prepaid_header,
            agent_key_header=agent_key_header,
            trial_header=trial_header,
            channel_header=channel_header,
            mpp_auth_values=mpp_auth_values,
            mpp_header=mpp_header,
        )
        finalized = await finalize_settled_response(inner, request, redis, slug)
        finalized = _finalize_mpp_receipt(finalized, request)
        request.state.idempotent_finalized = True
        if _should_cache_kasrelay_outcome(finalized):
            try:
                await redis.set(
                    result_key,
                    _encode_cached_idempotent_response(finalized, req_hash),
                    ex=_KASRELAY_IDEMP_TTL_SECONDS,
                )
            except RedisError:
                logger.warning("failed to cache KasRelay idempotent result for %s", slug)
        return finalized
    finally:
        await _release_redis_lock(redis, lock_key, lock_token)


async def _dispatch_proxy_payment(
    request: Request,
    slug: str,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    *,
    signature_header: str | None,
    k402_header: str | None,
    prepaid_header: str | None,
    agent_key_header: str | None = None,
    trial_header: str | None,
    channel_header: str | None,
    mpp_auth_values: list[str],
    mpp_header: str | None,
) -> Response:
    # GateKeeper MPP (method="kaspa"): Authorization: Payment; never combined with any other payment header.
    if len(mpp_auth_values) > 1:
        return _error(400, "invalid_payment_header", "send at most one Authorization: Payment header")
    if agent_key_header is not None:
        if (
            signature_header
            or k402_header is not None
            or prepaid_header is not None
            or trial_header is not None
            or channel_header is not None
            or mpp_header is not None
        ):
            return _error(
                400,
                "invalid_payment_header",
                f"{HEADER_AGENT_BUDGET_KEY} must not be combined with another payment header",
            )
        return await _pay_with_agent_key(request, session, client, oracle, endpoint, method, path, agent_key_header)

    if mpp_header is not None:
        if (
            signature_header
            or k402_header is not None
            or prepaid_header is not None
            or trial_header is not None
            or channel_header is not None
        ):
            return _error(
                400,
                "invalid_payment_header",
                "Authorization: Payment must not be combined with another payment header",
            )
        return await _pay_with_mpp(
            request, session, redis, client, engine, oracle, endpoint, merchant_address, method, path, mpp_header
        )

    # kasgate-channels-v1 (testnet-10): a buyer-signed channel voucher; never combined with any other payment header.
    if channel_header is not None:
        if signature_header or k402_header is not None or prepaid_header is not None or trial_header is not None:
            return await _channel_failure(
                request,
                redis,
                channel_offer_for(endpoint),
                "invalid_payment_header",
                f"send {HEADER_CHANNEL_VOUCHER} alone",
            )
        return await _pay_with_channel(request, session, redis, client, engine, endpoint, method, path, channel_header)

    # CONTRACT v2.12: a signed free trial call; never combined with any payment header.
    if trial_header is not None:
        if signature_header or k402_header is not None or prepaid_header is not None:
            return await trial_payment_error(
                request,
                redis,
                endpoint,
                merchant_address,
                oracle,
                "invalid_payment_header",
                f"send {HEADER_TRIAL_CALL} alone, not together with a payment header",
            )
        return await _pay_with_trial(
            request, session, redis, client, oracle, endpoint, merchant_address, method, path, trial_header
        )
    # CONTRACT v2.11: a signed prepaid debit, accepted on every endpoint; never combined with an on-chain payment.
    if prepaid_header is not None:
        if signature_header or k402_header is not None:
            return await prepaid_only_error(
                endpoint,
                merchant_address,
                oracle,
                "invalid_payment_header",
                f"send {HEADER_PREPAID_DEBIT} alone, not together with an on-chain payment header",
                request=request,
                redis=redis,
            )
        return await _pay_with_prepaid(
            request, session, redis, client, oracle, endpoint, merchant_address, method, path, prepaid_header
        )
    # A prepaid-only endpoint has no on-chain terms: no nonce, k402 offer or exact offer is ever minted for it, and
    # an on-chain payment header (e.g. for an offer issued before the merchant switched it) is refused unpaid.
    if endpoint.prepaid_only:
        if signature_header or k402_header is not None:
            return await prepaid_only_error(
                endpoint,
                merchant_address,
                oracle,
                "invalid_payment_header",
                "this endpoint is paid from a prepaid balance only",
                request=request,
                redis=redis,
            )
        return with_trial_offer(
            await prepaid_only_error(
                endpoint,
                merchant_address,
                oracle,
                "payment_required",
                "this endpoint is paid from a prepaid balance only",
                request=request,
                redis=redis,
            ),
            endpoint,
        )

    if k402_header is not None:
        if signature_header:
            return await _challenge_error(
                request,
                redis,
                endpoint,
                merchant_address,
                oracle,
                "invalid_payment_header",
                f"send either {HEADER_PAYMENT_SIGNATURE} or {HEADER_K402_PAYMENT}, not both",
            )
        return await _pay_with_k402(
            request, session, redis, client, engine, oracle, endpoint, merchant_address, method, path, k402_header
        )

    if not signature_header:
        return with_trial_offer(
            await _challenge_error(
                request,
                redis,
                endpoint,
                merchant_address,
                oracle,
                "payment_required",
                "payment is required to access this resource",
                limited=False,
            ),
            endpoint,
        )
    exact_v2_data = _exact_v2_header_data(signature_header)
    if exact_v2_data is not None:
        return await _pay_with_exact_v2(
            request, session, redis, client, engine, oracle, endpoint, merchant_address, path, exact_v2_data
        )
    try:
        signature = PaymentSignature.from_header(signature_header)
    except ValidationError as exc:
        description = str(exc).lower()
        code = "wrong_network" if "prefix" in description or "network" in description else "invalid_payment_header"
        return await _challenge_error(
            request, redis, endpoint, merchant_address, oracle, code, f"{HEADER_PAYMENT_SIGNATURE} header is invalid"
        )
    except ValueError:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "invalid_payment_header",
            f"{HEADER_PAYMENT_SIGNATURE} header is malformed",
        )

    return await _pay_with_v1_signature(
        request, session, redis, client, engine, oracle, endpoint, merchant_address, method, path, signature
    )


async def _pay_with_v1_signature(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    signature: PaymentSignature,
) -> Response:
    settings = get_settings()
    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    tx_id = signature.txId
    nonce = signature.nonce
    fee_mismatch = False
    try:
        challenge = await _load_challenge(redis, nonce, expected_fee_bps=endpoint_x402_fee_bps(endpoint.agent_roles))
    except FeeRateMismatchError:
        challenge = None
        fee_mismatch = True
    except RedisError:
        logger.exception("payment challenge store unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    try:
        existing = await _find_settlement(session, tx_id, nonce)
    except SQLAlchemyError:
        logger.exception("settlement lookup failed")
        return _error(503, "service_unavailable", "settlement store is temporarily unavailable")
    if existing is not None:
        if _redelivery_allowed(settings, existing, signature, endpoint, request):
            return await _redeliver(session, redis, client, existing, method, prepared)
        return _error(409, "payment_replayed", "this transaction or payment nonce was already used")

    if fee_mismatch:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "fee_rate_mismatch",
            "the payment challenge uses a different fee rate; pay the fresh challenge",
        )
    if challenge is None:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "payment_expired",
            "the payment challenge is unknown or has expired; pay the fresh challenge",
        )
    required = challenge.required
    if challenge.slug != endpoint.slug:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "invalid_payment_header",
            "the payment nonce was issued for a different endpoint",
        )
    binding_error = _private_binding_error(endpoint, challenge.private_hd, required.payTo)
    if binding_error is not None:
        return await _challenge_error(
            request, redis, endpoint, merchant_address, oracle, "payment_expired", binding_error
        )
    prepared = _with_private_index(prepared, None if challenge.private_hd is None else challenge.private_hd.index)

    # Pure checks first: a malformed or mispaying transaction never reaches a lock or the node.
    try:
        pre_verified, tx = engine.verify(signature, required)
    except PaymentVerificationError as exc:
        return _verification_failure(exc, required)
    except Exception:
        logger.exception("unexpected failure while checking tx %s", tx_id)
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

    # The replay lock is taken BEFORE anything that talks to the node (resolve_inputs, settle) and before anything
    # is forwarded. The nonce claim comes first, so a refused tx lock never releases a lock owned by another request.
    tx_locked = False
    try:
        if await redis.set(nonce_lock_key(nonce), tx_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS):
            tx_locked = bool(await redis.set(lock_key(tx_id), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
            if not tx_locked:
                await redis.delete(nonce_lock_key(nonce))
    except RedisError:
        logger.exception("replay lock unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    if not tx_locked:
        return _error(409, "payment_replayed", "this transaction or payment nonce is already being processed")

    # Only a failure in here releases the locks; success keeps them for the rest of their TTL.
    try:
        await engine.resolve_inputs(signature, tx)
        verified = await engine.settle(tx, pre_verified, required)
    except PaymentVerificationError as exc:
        await _release_payment_locks(redis, tx_id, nonce)
        return _verification_failure(exc, required)
    except Exception:
        await _release_payment_locks(redis, tx_id, nonce)
        logger.exception("unexpected failure while verifying tx %s", tx_id)
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

    await _hold_delivery_lock(redis, tx_id)
    try:
        return await _settle_and_deliver(
            request,
            session,
            redis,
            client,
            oracle,
            endpoint,
            required.payTo if challenge.private_hd is not None else merchant_address,
            SettlementTerms.for_v1(required, challenge.private_hd),
            verified,
            method,
            prepared,
        )
    finally:
        await _drop_delivery_lock(redis, tx_id)


async def _attach_fresh_mpp_www_authenticate(
    response: Response,
    request: Request,
    redis: Redis,
    endpoint: Endpoint,
    merchant_address: str,
    oracle: RateProvider,
) -> Response:
    """Ensure failed MPP attempts carry a fresh WWW-Authenticate challenge and never Payment-Receipt."""
    if HEADER_PAYMENT_RECEIPT in response.headers:
        del response.headers[HEADER_PAYMENT_RECEIPT]
    if response.status_code not in (402, 409) or HEADER_WWW_AUTHENTICATE in response.headers:
        return response
    if endpoint.prepaid_only:
        fresh = await prepaid_only_error(
            endpoint,
            merchant_address,
            oracle,
            "payment_required",
            "payment is required to access this resource",
            request=request,
            redis=redis,
        )
    else:
        fresh = await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "payment_required",
            "payment is required to access this resource",
            limited=False,
        )
    if fresh.status_code == 402:
        for hdr in fresh.headers.getlist(HEADER_WWW_AUTHENTICATE):
            response.headers.append(HEADER_WWW_AUTHENTICATE, hdr)
    return response


async def _pay_with_mpp(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    header_value: str,
) -> Response:
    """Handle Authorization: Payment <base64url-nopad JSON> for method='kaspa' (charge and session intents)."""

    async def mpp_challenge_failure(code: str, message: str) -> Response:
        if endpoint.prepaid_only:
            return await prepaid_only_error(
                endpoint, merchant_address, oracle, code, message, request=request, redis=redis
            )
        return await _challenge_error(request, redis, endpoint, merchant_address, oracle, code, message)

    try:
        credential = parse_mpp_authorization(header_value)
    except MppParseError as exc:
        if exc.status_code == 400:
            return _error(400, exc.code, exc.message)
        return await mpp_challenge_failure(exc.code, exc.message)

    try:
        body = await _read_body(request)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    try:
        stored = await load_mpp_challenge(redis, credential.challenge.id)
    except RedisError:
        logger.exception("MPP challenge store unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")

    binding_err = verify_mpp_challenge_binding(
        credential,
        stored,
        endpoint_id=endpoint.id,
        expected_realm=gateway_realm(request),
        body=body,
    )
    if binding_err is not None or stored is None:
        code, msg = binding_err or ("payment_expired", "MPP challenge is unknown or has expired")
        return await mpp_challenge_failure(code, msg)

    payload = credential.payload
    if isinstance(payload, MppTxidPayload):
        if endpoint.prepaid_only:
            return await prepaid_only_error(
                endpoint,
                merchant_address,
                oracle,
                "invalid_payment_header",
                "this endpoint is paid from a prepaid balance only",
                request=request,
                redis=redis,
            )
        if not stored.k402_payment_id:
            return await mpp_challenge_failure("payment_expired", "the MPP charge challenge is no longer valid")
        # The MPP charge quotes the untagged v1 split; the k402 offer behind k402_payment_id adds k402's random
        # sompi tag. Verify the txid against exactly what WWW-Authenticate: Payment quoted.
        charge_quote = quoted_charge_terms(stored)
        if charge_quote is None:
            return await mpp_challenge_failure("payment_expired", "the MPP charge challenge is no longer valid")
        request.state.mpp_context = MppRequestContext(
            intent=MPP_INTENT_CHARGE, challenge_id=stored.challenge_id, network=stored.network
        )
        resp = await _pay_with_k402(
            request,
            session,
            redis,
            client,
            engine,
            oracle,
            endpoint,
            merchant_address,
            method,
            path,
            f"kaspa-utxo {payload.txid} {stored.k402_payment_id}",
            mpp_quote=charge_quote,
        )
        if isinstance(resp, UpstreamResponse) and 200 <= resp.status_code < 400:
            try:
                await _kasrelay_snapshot_mpp_auth(redis, request, stored.challenge_id)
                await consume_mpp_challenge(redis, stored.challenge_id)
            except RedisError:
                logger.warning("could not consume MPP challenge %s", stored.challenge_id)
            return resp
        return await _attach_fresh_mpp_www_authenticate(resp, request, redis, endpoint, merchant_address, oracle)

    if isinstance(payload, MppRawTxPayload):
        if endpoint.prepaid_only:
            return await prepaid_only_error(
                endpoint,
                merchant_address,
                oracle,
                "invalid_payment_header",
                "this endpoint is paid from a prepaid balance only",
                request=request,
                redis=redis,
            )
        if not stored.v1_nonce:
            return await mpp_challenge_failure("payment_expired", "the MPP charge challenge is no longer valid")
        try:
            tx_id = resolve_raw_tx_id(payload)
            signature = PaymentSignature(
                txId=tx_id,
                rawTx=payload.rawTx,
                payerAddress=payload.payerAddress,
                nonce=stored.v1_nonce,
                payerProof=payload.payerSignature,
            )
        except MppParseError as exc:
            return await mpp_challenge_failure(exc.code, exc.message)
        except ValidationError as exc:
            description = str(exc).lower()
            code = "wrong_network" if "prefix" in description or "network" in description else "invalid_payment_header"
            return await mpp_challenge_failure(code, "Authorization: Payment rawTx payload is invalid")
        request.state.mpp_context = MppRequestContext(
            intent=MPP_INTENT_CHARGE, challenge_id=stored.challenge_id, network=stored.network
        )
        resp = await _pay_with_v1_signature(
            request, session, redis, client, engine, oracle, endpoint, merchant_address, method, path, signature
        )
        if isinstance(resp, UpstreamResponse) and 200 <= resp.status_code < 400:
            try:
                await _kasrelay_snapshot_mpp_auth(redis, request, stored.challenge_id)
                await consume_mpp_challenge(redis, stored.challenge_id)
            except RedisError:
                logger.warning("could not consume MPP challenge %s", stored.challenge_id)
            return resp
        return await _attach_fresh_mpp_www_authenticate(resp, request, redis, endpoint, merchant_address, oracle)

    if isinstance(payload, MppPrepaidPayload):
        try:
            prepaid_header = PrepaidDebitHeader(nonce=payload.nonce, signature=payload.signature).to_header()
        except (ValidationError, ValueError):
            return await mpp_challenge_failure(
                "invalid_payment_header", "Authorization: Payment prepaid payload is invalid"
            )
        request.state.mpp_context = MppRequestContext(
            intent=MPP_INTENT_SESSION, challenge_id=stored.challenge_id, network=stored.network
        )
        resp = await _pay_with_prepaid(
            request, session, redis, client, oracle, endpoint, merchant_address, method, path, prepaid_header
        )
        if isinstance(resp, UpstreamResponse) and 200 <= resp.status_code < 400:
            try:
                await _kasrelay_snapshot_mpp_auth(redis, request, stored.challenge_id)
                await consume_mpp_challenge(redis, stored.challenge_id)
            except RedisError:
                logger.warning("could not consume MPP challenge %s", stored.challenge_id)
            return resp
        return await _attach_fresh_mpp_www_authenticate(resp, request, redis, endpoint, merchant_address, oracle)

    return await mpp_challenge_failure("invalid_payment_header", "unsupported MPP payload type")


async def _pay_with_k402(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    header_value: str,
    mpp_quote: MppChargeQuote | None = None,
) -> Response:
    """CONTRACT v2.9: a paid call carrying `X-K402-Payment: kaspa-utxo <txid> <payment_id>`.

    `mpp_quote` is set only for an MPP `Authorization: Payment` txid credential: the outputs are then checked against
    the untagged amounts quoted by that MPP challenge instead of the k402 offer's tagged amounts. The replay lookups,
    locks, settlement row and offer consumption stay exactly the k402 ones.
    """
    settings = get_settings()
    try:
        payment = K402PaymentHeader.from_header(header_value)
    except ValueError:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "invalid_payment_header",
            f"{HEADER_K402_PAYMENT} must be 'kaspa-utxo <64-hex txid> <payment_id>'",
        )
    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    tx_id, payment_id = payment.tx_id, payment.payment_id
    try:
        stored = await _load_k402_offer(redis, payment_id)
    except RedisError:
        logger.exception("k402 offer store unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    try:
        existing = await _find_k402_settlement(session, tx_id, payment_id)
    except SQLAlchemyError:
        logger.exception("settlement lookup failed")
        return _error(503, "service_unavailable", "settlement store is temporarily unavailable")
    if existing is not None:
        if _k402_redelivery_allowed(settings, existing, payment, endpoint, request):
            return await _redeliver(session, redis, client, existing, method, prepared)
        return _error(409, "payment_replayed", "this transaction or payment_id was already used")

    if stored is None:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "payment_expired",
            "the k402 offer is unknown or has expired; pay the fresh offer",
        )
    offer = stored.offer
    if stored.slug != endpoint.slug:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "invalid_payment_header",
            "the payment_id was issued for a different endpoint",
        )
    # KasRelay endpoints expect 150 bps; standard endpoints expect 100 bps on every network.
    expected_fee = compute_fee_split(offer.total_sompi, fee_bps=endpoint_x402_fee_bps(endpoint.agent_roles))
    if offer.fee_sompi != expected_fee.fee_sompi:
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "fee_rate_mismatch",
            "the k402 offer uses a different fee rate; pay the fresh offer",
        )
    # An unbound k402 offer is honoured only when it pays the seller's static address (minted before enabling).
    binding_error = _private_binding_error(
        endpoint,
        stored.private_hd,
        offer.pay_to,
        allow_unbound=offer.pay_to == merchant_address,
    )
    if binding_error is not None:
        return await _challenge_error(
            request, redis, endpoint, merchant_address, oracle, "payment_expired", binding_error
        )
    prepared = _with_private_index(prepared, None if stored.private_hd is None else stored.private_hd.index)

    # payment_id claim first, then the SHARED txId lock, so a txId cannot be claimed through both bindings at once and
    # a refused txId lock never releases a lock owned by another request.
    tx_locked = False
    try:
        if await redis.set(k402_lock_key(payment_id), tx_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS):
            tx_locked = bool(await redis.set(lock_key(tx_id), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
            if not tx_locked:
                await redis.delete(k402_lock_key(payment_id))
    except RedisError:
        logger.exception("replay lock unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    if not tx_locked:
        return _error(409, "payment_replayed", "this transaction or payment_id is already being processed")

    verify_offer = offer
    if mpp_quote is not None:
        quoted = _mpp_exact_offer(offer, mpp_quote)
        if (
            quoted is not None
            and quoted.fee_sompi
            != compute_fee_split(quoted.total_sompi, fee_bps=endpoint_x402_fee_bps(endpoint.agent_roles)).fee_sompi
        ):
            await _release_k402_locks(redis, tx_id, payment_id)
            return await _challenge_error(
                request,
                redis,
                endpoint,
                merchant_address,
                oracle,
                "fee_rate_mismatch",
                "the MPP charge challenge uses a different fee rate; pay the fresh challenge",
            )
        if quoted is None:
            await _release_k402_locks(redis, tx_id, payment_id)
            return await _challenge_error(
                request,
                redis,
                endpoint,
                merchant_address,
                oracle,
                "payment_expired",
                "the MPP charge challenge no longer matches its payment offer; pay the fresh challenge",
            )
        verify_offer = quoted
    try:
        if mpp_quote is None:
            verified = await engine.verify_k402(tx_id, verify_offer)
        else:
            # MPP txid payments carry no k402 sompi tag, so the transaction must bind itself to this challenge
            # with the payload kasgate:v1:<memo>; otherwise an unsettled tx could be redeemed on another challenge.
            verified = await engine.verify_k402(tx_id, verify_offer, required_payload=payment_payload(mpp_quote.memo))
    except PaymentVerificationError as exc:
        await _release_k402_locks(redis, tx_id, payment_id)
        if isinstance(exc, RpcUnavailableError):
            logger.warning("k402 payment not verified, node unavailable: %s", exc.message)
            return _error(503, "rpc_unavailable", exc.message, headers={"Retry-After": "5"})
        if exc.code == "quorum_disagreement":
            return _error(409, "quorum_disagreement", exc.message)
        code = exc.code if exc.code in _K402_VERIFICATION_CODES else "tx_rejected"
        return await _challenge_error(request, redis, endpoint, merchant_address, oracle, code, exc.message)
    except Exception:
        await _release_k402_locks(redis, tx_id, payment_id)
        logger.exception("unexpected failure while verifying k402 tx %s", tx_id)
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

    await _hold_delivery_lock(redis, tx_id)
    try:
        return await _settle_and_deliver(
            request,
            session,
            redis,
            client,
            oracle,
            endpoint,
            offer.pay_to if stored.private_hd is not None else merchant_address,
            SettlementTerms.for_k402(stored),
            verified,
            method,
            prepared,
        )
    finally:
        await _drop_delivery_lock(redis, tx_id)


def _mpp_exact_offer(offer: K402UtxoOffer, quote: MppChargeQuote) -> K402UtxoOffer | None:
    """The stored k402 offer with its tagged amounts replaced by the untagged outputs the MPP challenge quoted.

    Only the amounts change, so the engine runs the same exact output checks (index, locking script, exact merchant
    and treasury values, fee floor). None when the quote pays a different merchant or fee address than the offer, or
    does not form a valid offer.
    """
    if quote.merchant_address != offer.pay_to:
        return None
    fee_to = quote.fee_address or offer.facilitator_fee.to
    if fee_to != offer.facilitator_fee.to:
        return None
    try:
        return K402UtxoOffer.model_validate(
            offer.model_dump(mode="json")
            | {
                "amount_sompi": str(quote.merchant_amount_sompi),
                "facilitator_fee": offer.facilitator_fee.model_dump(mode="json")
                | {"sompi": str(quote.fee_amount_sompi), "to": fee_to},
            }
        )
    except ValidationError:
        return None


async def _release_k402_locks(redis: Redis, tx_id: str, payment_id: str) -> None:
    """Drop the shared txId lock and the payment_id claim after a FAILED k402 verification so the payer can retry."""
    try:
        await redis.delete(lock_key(tx_id), k402_lock_key(payment_id))
    except RedisError:
        logger.error("could not release replay lock for %s; it will expire in %ss", tx_id, REPLAY_LOCK_TTL_SECONDS)


# ---------------------------------------------------------------- kaspa-exact-v2 (CONTRACT v2.10)


def _exact_v2_header_data(header: str) -> dict[str, object] | None:
    """The decoded header when it is an x402 v2 PaymentPayload (has `accepted` or `payload`), else None (v1)."""
    try:
        data = decode_header_json(header, MAX_EXACT_V2_HEADER_BYTES)
    except ValueError:
        return None
    if isinstance(data, dict) and ("accepted" in data or "payload" in data):
        return data
    return None


def _request_body_text(body: bytes) -> str | None:
    """The body as the official client fingerprints it: the text it sent, JSON null when there is none."""
    if not body:
        return None
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PaymentVerificationError(
            "invalid_exact_payment", "kaspa-exact-v2 requests must have no body or a UTF-8 text body"
        ) from exc


async def _find_exact_settlement(session: AsyncSession, tx_id: str, payment_identifier: str) -> Settlement | None:
    """The settlement that already uses this txId (any binding) or this payment identifier; the txId match wins."""
    rows = (
        (
            await session.execute(
                select(Settlement).where(
                    or_(Settlement.tx_id == tx_id, Settlement.payment_identifier == payment_identifier)
                )
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if row.tx_id == tx_id:
            return row
    return rows[0] if rows else None


def _exact_redelivery_allowed(
    settings: Settings,
    settlement: Settlement,
    checked: ExactV2Verification,
    endpoint: Endpoint,
    request: Request,
) -> bool:
    """payment-identifier idempotency: the same identifier, transaction, request fingerprint, payer, endpoint, method
    and path, with no upstream result or a 5xx, inside the redelivery window and below the attempt cap. The request
    was re-verified in full (authorization signature included) before this is consulted."""
    if settlement.status != SettlementStatus.SETTLED or settlement.settled_at is None:
        return False
    age = datetime.now(UTC) - settlement.settled_at
    return (
        settlement.payment_scheme == SCHEME_EXACT_V2
        and settlement.tx_id == checked.payment.tx_id
        and settlement.payment_identifier == checked.payment_identifier
        and settlement.request_hash == checked.request_hash
        and settlement.payer_address == checked.payment.payer_address
        and settlement.endpoint_id == endpoint.id
        and settlement.request_method == request.method
        and settlement.request_path == request.url.path
        and (settlement.upstream_status_code is None or settlement.upstream_status_code >= 500)
        and age < timedelta(seconds=settings.redelivery_window_seconds)
        and settlement.delivery_attempts < settings.redelivery_max_attempts
    )


async def _release_exact_locks(
    redis: Redis, tx_id: str, payment_identifier: str, offer_lock: str | None = None
) -> None:
    keys = [lock_key(tx_id), payment_identifier_lock_key(payment_identifier)]
    if offer_lock is not None:
        keys.append(offer_lock)
    try:
        await redis.delete(*keys)
    except RedisError:
        logger.error("could not release replay lock for %s; it will expire in %ss", tx_id, REPLAY_LOCK_TTL_SECONDS)


async def _exact_failure(
    request: Request,
    redis: Redis,
    endpoint: Endpoint,
    merchant_address: str,
    oracle: RateProvider,
    exc: PaymentVerificationError,
) -> JSONResponse:
    if isinstance(exc, RpcUnavailableError):
        logger.warning("kaspa-exact-v2 payment not settled, node unavailable: %s", exc.message)
        return _error(503, "rpc_unavailable", exc.message, headers={"Retry-After": "5"})
    if exc.code == "payment_replayed":
        return _error(409, "payment_replayed", exc.message)
    if exc.code == "quorum_disagreement":
        return _error(409, "quorum_disagreement", exc.message)
    code = exc.code if exc.code in _EXACT_V2_VERIFICATION_CODES else "tx_rejected"
    return await _challenge_error(request, redis, endpoint, merchant_address, oracle, code, exc.message)


async def _unknown_exact_offer(
    request: Request, redis: Redis, endpoint: Endpoint, merchant_address: str, oracle: RateProvider
) -> JSONResponse:
    """`accepted` is not a live offer for this slug (never issued, altered, or expired): 402 with fresh offers."""
    return await _challenge_error(
        request,
        redis,
        endpoint,
        merchant_address,
        oracle,
        "payment_expired",
        "invalid_kaspa_x402_accepted: `accepted` is not a current kaspa-exact-v2 offer for this resource "
        "(unknown, altered or expired); pay the fresh offer",
    )


async def _pay_with_exact_v2(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    path: str,
    data: dict[str, object],
) -> Response:
    """CONTRACT v2.10: a paid call whose PAYMENT-SIGNATURE is a kaspa-x402 `exact` / `kaspa-exact-v2` PaymentPayload.

    `accepted` must be an offer this gateway issued for this slug (stored with its LOCKED amount and rate); a settled
    payment may also be recognised by its own `accepted` for idempotent redelivery after the offer has expired. Every
    402 here carries fresh offers (rate limited like any new challenge).
    """
    settings = get_settings()
    method = request.method.upper()
    try:
        payment = ExactV2PaymentPayload.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"])
        return await _challenge_error(
            request,
            redis,
            endpoint,
            merchant_address,
            oracle,
            "invalid_payment_header",
            f"{HEADER_PAYMENT_SIGNATURE} is not a valid kaspa-exact-v2 PaymentPayload ({location}: {first['msg']})",
        )
    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    try:
        stored = await _load_exact_offer(redis, endpoint.slug, payment.accepted)
    except RedisError:
        logger.exception("kaspa-exact-v2 offer store unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    # Without a stored offer the client's own `accepted` is only used to recognise an already-settled payment: the
    # request hash binds it, and nothing is settled against it.
    requirement = stored.requirement if stored is not None else payment.accepted

    try:
        request_hash = http_request_hash(
            method, resource_url(request), _request_body_text(prepared.body), payment_requirements_hash(requirement)
        )
        # Pure checks first, without expiry so an idempotent retry of a settled payment can still be recognised.
        checked = await asyncio.to_thread(
            engine.verify_exact_v2, payment, requirement, request_hash=request_hash, check_expiry=False
        )
    except PaymentVerificationError as exc:
        if stored is None and not isinstance(exc, RpcUnavailableError):
            return await _unknown_exact_offer(request, redis, endpoint, merchant_address, oracle)
        return await _exact_failure(request, redis, endpoint, merchant_address, oracle, exc)
    except Exception:
        logger.exception("unexpected failure while checking a kaspa-exact-v2 payment")
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")
    tx_id = checked.payment.tx_id
    payment_identifier = checked.payment_identifier

    try:
        existing = await _find_exact_settlement(session, tx_id, payment_identifier)
    except SQLAlchemyError:
        logger.exception("settlement lookup failed")
        return _error(503, "service_unavailable", "settlement store is temporarily unavailable")
    if existing is not None:
        if _exact_redelivery_allowed(settings, existing, checked, endpoint, request):
            header = _exact_settlement_header(existing, checked.payment_output_index)
            return await _redeliver(session, redis, client, existing, method, prepared, header)
        if existing.payment_identifier == payment_identifier and existing.request_hash != request_hash:
            message = "kaspa_payment_identifier_conflict: this payment identifier was used for a different request"
        else:
            message = "this transaction or payment identifier was already used"
        return _error(409, "payment_replayed", message)

    if stored is None:
        return await _unknown_exact_offer(request, redis, endpoint, merchant_address, oracle)
    binding_error = _private_binding_error(endpoint, stored.private_hd, requirement.payTo)
    if binding_error is not None:
        return await _challenge_error(
            request, redis, endpoint, merchant_address, oracle, "payment_expired", binding_error
        )
    prepared = _with_private_index(prepared, None if stored.private_hd is None else stored.private_hd.index)
    try:
        check_authorization_expiry(payment, requirement, datetime.now(UTC))
    except PaymentVerificationError as exc:
        return await _exact_failure(request, redis, endpoint, merchant_address, oracle, exc)

    # payment-identifier claim first, then the replay lock SHARED with kaspa-exact-v1 and k402 (`kasgate:tx:{txId}`),
    # so a refused txId lock never releases a lock owned by another request.
    tx_locked = False
    try:
        if await redis.set(payment_identifier_lock_key(payment_identifier), tx_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS):
            tx_locked = bool(await redis.set(lock_key(tx_id), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
            if not tx_locked:
                await redis.delete(payment_identifier_lock_key(payment_identifier))
    except RedisError:
        logger.exception("replay lock unavailable")
        return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
    if not tx_locked:
        return _error(409, "payment_replayed", "this transaction or payment identifier is already being processed")
    offer_key = exact_offer_key(endpoint.slug, payment_requirements_hash(requirement))
    offer_lock: str | None = None
    if stored.private_hd is not None:
        # kasgate-private-402-v1: one payment per private exact offer, so its derived address is paid at most once.
        claim = exact_offer_lock_key(offer_key)
        try:
            claimed = bool(await redis.set(claim, tx_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
        except RedisError:
            await _release_exact_locks(redis, tx_id, payment_identifier)
            logger.exception("replay lock unavailable")
            return _error(503, "service_unavailable", "payment replay protection is temporarily unavailable")
        if not claimed:
            await _release_exact_locks(redis, tx_id, payment_identifier)
            return _error(409, "payment_replayed", "this Private 402 offer is already being paid")
        offer_lock = claim

    try:
        await engine.resolve_exact_v2_inputs(checked)
        verified = await engine.settle_exact_v2(checked)
    except PaymentVerificationError as exc:
        await _release_exact_locks(redis, tx_id, payment_identifier, offer_lock)
        return await _exact_failure(request, redis, endpoint, merchant_address, oracle, exc)
    except Exception:
        await _release_exact_locks(redis, tx_id, payment_identifier, offer_lock)
        logger.exception("unexpected failure while settling kaspa-exact-v2 tx %s", tx_id)
        return _error(503, "service_unavailable", "payment verification is temporarily unavailable")

    output_index = checked.payment_output_index
    await _hold_delivery_lock(redis, tx_id)
    try:
        return await _settle_and_deliver(
            request,
            session,
            redis,
            client,
            oracle,
            endpoint,
            requirement.payTo if stored.private_hd is not None else merchant_address,
            SettlementTerms.for_exact_v2(checked, stored.locked_rate, stored.private_hd, offer_key),
            verified,
            method,
            prepared,
            lambda row: _exact_settlement_header(row, output_index),
        )
    finally:
        await _drop_delivery_lock(redis, tx_id)


# ---------------------------------------------------------------- prepaid credit (CONTRACT v2.11)
#
# A buyer deposits once with an ordinary kaspa-exact-v1 split payment (output 0 merchant, output 1 treasury, fee
# max(fee-version rate, 0.2 KAS): 1.0 % at fee version 2, legacy 1.5 % at v1; total >= 0.6 KAS; app/prepaid.py)
# and is credited the merchant share. Later calls carry
# `X-KasGate-Prepaid: Base64(JSON{nonce, signature})`, where `signature` signs the debit challenge minted by
# POST /v1/prepaid/challenge (build_prepaid_debit_message: domain, payer, merchant, method, path + query, body hash,
# amount, nonce, expiry). The gateway rebuilds that message from the stored challenge AND the request it is actually
# serving, takes `kasgate:prepaid:noncelock:{nonce}`, then debits the balance with a conditional UPDATE (never below
# zero) and inserts the debit (unique nonce) in ONE transaction, consumes the challenge and forwards. No response or
# a 5xx from the upstream refunds the debit. Nothing in this path touches the chain.

PREPAID_DEPOSIT_PREFIX: Final = "kasgate:prepaid:deposit:"
PREPAID_CHALLENGE_PREFIX: Final = "kasgate:prepaid:challenge:"
PREPAID_NONCE_LOCK_PREFIX: Final = "kasgate:prepaid:noncelock:"
PREPAID_REFUND_DEAD_LETTER_KEY: Final = "kasgate:deadletter:prepaid-refunds"


def prepaid_deposit_key(nonce: str) -> str:
    return f"{PREPAID_DEPOSIT_PREFIX}{nonce}"


def prepaid_challenge_key(nonce: str) -> str:
    return f"{PREPAID_CHALLENGE_PREFIX}{nonce}"


def prepaid_nonce_lock_key(nonce: str) -> str:
    return f"{PREPAID_NONCE_LOCK_PREFIX}{nonce}"


def verify_prepaid_signature(message: str, signature: str, public_key: str) -> bool:
    try:
        return bool(verify_message(message, signature, PublicKey(public_key)))
    except Exception:
        return False


def request_path_and_query(request: Request) -> str:
    """The raw (percent-encoded) request path plus `?query`: the `Path` a prepaid debit is bound to."""
    raw_path = request.scope.get("raw_path")
    path = raw_path.decode("latin-1").split("?", 1)[0] if isinstance(raw_path, bytes) else request.url.path
    query = request.scope.get("query_string", b"")
    query_text = query.decode("latin-1") if isinstance(query, bytes) else ""
    return path + (f"?{query_text}" if query_text else "")


async def prepaid_price(endpoint: Endpoint, oracle: RateProvider) -> tuple[int, Decimal | None]:
    """Per-call prepaid debit in sompi and the KAS/USD rate it was quoted at (USD-priced endpoints only).

    KAS-priced: price_sompi, whatever its size. USD-priced: ceil conversion WITHOUT the 0.6 KAS on-chain floor.
    Raises OracleUnavailableError (USD, oracle down) or ValueError (unpriceable row).
    """
    if endpoint.price_currency is PriceCurrency.KAS:
        if endpoint.price_sompi is None or endpoint.price_sompi <= 0:
            raise ValueError("KAS-priced endpoint is missing price_sompi")
        return endpoint.price_sompi, None
    if endpoint.price_usd_micros is None:
        raise ValueError("USD-priced endpoint is missing price_usd_micros")
    try:
        rate = await oracle.get_rate()
    except OracleUnavailableError:
        raise
    except Exception as exc:
        raise OracleUnavailableError("KAS/USD rate is unavailable") from exc
    return usd_micros_to_prepaid_sompi(endpoint.price_usd_micros, rate), rate


def build_prepaid_offer(endpoint: Endpoint, merchant_address: str, amount_sompi: int) -> PrepaidOffer:
    settings = get_settings()
    base = settings.public_base_url
    return PrepaidOffer(
        network=settings.kaspa_network,
        amount=str(amount_sompi),
        payTo=merchant_address,
        merchantId=endpoint.merchant_id,
        prepaidOnly=endpoint.prepaid_only,
        minDepositSompi=str(min_price_sompi()),
        depositQuoteUrl=f"{base}/v1/prepaid/deposits/quote",
        depositUrl=f"{base}/v1/prepaid/deposits",
        challengeUrl=f"{base}/v1/prepaid/challenge",
        balanceUrl=f"{base}/v1/prepaid/balance?slug={endpoint.slug}",
        fundAndPayUrl=f"{base}/v1/prepaid/fund-and-pay",
    )


async def prepaid_only_error(
    endpoint: Endpoint,
    merchant_address: str,
    oracle: RateProvider,
    error: str,
    message: str,
    *,
    status_code: int = 402,
    amount_sompi: int | None = None,
    request: Request | None = None,
    redis: Redis | None = None,
) -> JSONResponse:
    """An x402 error whose `accepts` is the prepaid offer only. No on-chain challenge, nonce or Redis key is minted.

    Used for every 402 of a prepaid-only endpoint and for prepaid debit failures. A USD price that cannot be
    quoted right now is 503 price_unavailable, exactly like the on-chain path.
    """
    if amount_sompi is None:
        try:
            amount_sompi, _rate = await prepaid_price(endpoint, oracle)
        except OracleUnavailableError as exc:
            logger.warning("USD price unavailable for %s: %s", endpoint.slug, exc)
            return _error(503, "price_unavailable", "KAS/USD price is temporarily unavailable")
        except ValueError as exc:
            logger.error("endpoint %s cannot be priced: %s", endpoint.slug, exc)
            return _error(503, "service_unavailable", "endpoint price is not currently payable")
    offer = build_prepaid_offer(endpoint, merchant_address, amount_sompi)
    content = X402ErrorBody.model_validate(
        {"error": error, "message": message, "accepts": [offer.model_dump(mode="json")]}
    ).model_dump(mode="json")
    response = JSONResponse(status_code=status_code, content=content)
    metadata = private402_metadata(endpoint)
    if status_code == 402 and metadata is not None:
        # A prepaid_only private endpoint has no PAYMENT-REQUIRED header: private402 rides in the body's extensions.
        attach_private402(response, metadata)
    if status_code == 402 and request is not None and redis is not None:
        try:
            body = await _read_body(request)
        except RequestRejectedError:
            body = b""
        try:
            session_www = await issue_mpp_session_header(redis, request, endpoint, merchant_address, amount_sompi, body)
            response.headers.append(HEADER_WWW_AUTHENTICATE, session_www)
        except RedisError:
            logger.exception("MPP session challenge store unavailable")
            return _error(503, "service_unavailable", "payment challenges are temporarily unavailable")
    return response


@dataclass(frozen=True)
class StoredPrepaidChallenge:
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    payer_public_key: str
    method: str
    path: str
    body_hash: str
    amount_sompi: int
    kas_usd_rate: Decimal | None
    expires_at: datetime

    def message(self, nonce: str) -> str:
        return build_prepaid_debit_message(
            domain=auth_domain(),
            address=self.payer_address,
            merchant_id=self.merchant_id,
            method=self.method,
            path=self.path,
            body_hash=self.body_hash,
            amount_sompi=self.amount_sompi,
            nonce=nonce,
            expires_at=self.expires_at,
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "slug": self.slug,
                "merchantId": str(self.merchant_id),
                "payerAddress": self.payer_address,
                "payerPublicKey": self.payer_public_key,
                "method": self.method,
                "path": self.path,
                "bodyHash": self.body_hash,
                "amountSompi": str(self.amount_sompi),
                "kasUsdRate": None if self.kas_usd_rate is None else format(self.kas_usd_rate, "f"),
                "expiresAt": self.expires_at.isoformat(),
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> "StoredPrepaidChallenge":
        data = json.loads(raw)
        rate = data["kasUsdRate"]
        amount = int(data["amountSompi"])
        expires_at = datetime.fromisoformat(data["expiresAt"])
        public_key = data["payerPublicKey"]
        if amount <= 0 or expires_at.tzinfo is None or not re.fullmatch(r"[0-9a-f]{64}", public_key):
            raise ValueError("stored prepaid challenge is malformed")
        return cls(
            slug=str(data["slug"]),
            merchant_id=uuid.UUID(data["merchantId"]),
            payer_address=str(data["payerAddress"]),
            payer_public_key=public_key,
            method=str(data["method"]),
            path=str(data["path"]),
            body_hash=str(data["bodyHash"]),
            amount_sompi=amount,
            kas_usd_rate=None if rate is None else Decimal(rate),
            expires_at=expires_at,
        )


async def _load_prepaid_challenge(redis: Redis, nonce: str) -> StoredPrepaidChallenge | None:
    raw = await redis.get(prepaid_challenge_key(nonce))
    if raw is None:
        return None
    try:
        return StoredPrepaidChallenge.from_json(raw)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        logger.error("stored prepaid challenge %s is unreadable", nonce, exc_info=True)
        return None


def _prepaid_receipt_header(
    debit_id: uuid.UUID,
    nonce: str,
    amount: int,
    balance: int,
    status: str,
    metering: tuple[int, int, str] | None = None,
) -> str:
    return PrepaidReceipt(
        debitId=debit_id,
        nonce=nonce,
        amountSompi=str(amount),
        balanceSompi=str(balance),
        status="refunded" if status == PREPAID_DEBIT_REFUNDED else "debited",
        chargedSompi=None if metering is None else str(metering[1]),
        units=None if metering is None else metering[0],
        unit=None if metering is None else metering[2],
    ).to_header()


def metered_charge(
    endpoint: Endpoint, *, request_bytes: int, response_bytes: int, elapsed_seconds: float
) -> tuple[int, int]:
    """(units, charged sompi) for one metered call: at least one unit, at most `max_units_per_call`."""
    if endpoint.unit == "request_kb":
        raw = math.ceil(request_bytes / 1024)
    elif endpoint.unit == "response_kb":
        raw = math.ceil(response_bytes / 1024)
    else:
        raw = math.ceil(elapsed_seconds)
    units = min(max(raw, 1), endpoint.max_units_per_call or 1)
    return units, units * (endpoint.price_per_unit_sompi or 0)


async def _settle_metered_debit(
    session: AsyncSession, debit_id: uuid.UUID, charged: int, status_code: int
) -> int | None:
    """Keep `charged` of a metered debit and release the rest to the balance; the new balance, or None on failure."""
    try:
        debit = (
            await session.execute(
                select(PrepaidDebit)
                .where(PrepaidDebit.id == debit_id, PrepaidDebit.status == PREPAID_DEBIT_DEBITED)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if debit is None:
            await session.rollback()
            return None
        kept = min(charged, debit.amount_sompi)
        release = debit.amount_sompi - kept
        restored_credit = debit.credit_sompi - min(debit.credit_sompi, kept)
        balance = (
            await session.execute(
                update(PrepaidBalance)
                .where(PrepaidBalance.id == debit.balance_id)
                .values(
                    balance_sompi=PrepaidBalance.balance_sompi + release,
                    debited_sompi=PrepaidBalance.debited_sompi - release,
                    credit_balance_sompi=PrepaidBalance.credit_balance_sompi + restored_credit,
                    updated_at=func.now(),
                )
                .returning(PrepaidBalance.balance_sompi)
            )
        ).scalar_one()
        debit.amount_sompi = kept
        debit.credit_sompi = debit.credit_sompi - restored_credit
        debit.upstream_status_code = status_code
        await session.commit()
        return int(balance)
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("could not settle metered prepaid debit %s", debit_id)
        return None


async def _debit_balance(
    session: AsyncSession,
    endpoint: Endpoint,
    stored: StoredPrepaidChallenge,
    nonce: str,
    request: Request,
) -> tuple[uuid.UUID, int] | None:
    """Atomically take `amount` from the balance and insert the debit row. None = no balance or not enough.

    The conditional UPDATE serialises concurrent debits on the balance row and can never take it below zero (the
    ck_prepaid_balances_balance_not_negative constraint is the backstop). Raises IntegrityError when the nonce was
    already debited, SQLAlchemyError when the store fails; the caller rolls back.
    """
    amount = stored.amount_sompi
    # CONTRACT v2.14: failed-delivery credit is spent before deposited credit. Lock the row first so the part paid
    # from credit (recorded on the debit, and given back to credit if the debit is refunded) is exact.
    credit_before = (
        await session.execute(
            select(PrepaidBalance.credit_balance_sompi)
            .where(
                PrepaidBalance.merchant_id == endpoint.merchant_id,
                PrepaidBalance.payer_public_key == stored.payer_public_key,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    from_credit = min(amount, credit_before or 0)
    row = (
        await session.execute(
            update(PrepaidBalance)
            .where(
                PrepaidBalance.merchant_id == endpoint.merchant_id,
                PrepaidBalance.payer_public_key == stored.payer_public_key,
                # CONTRACT v2.13: only spendable credit pays calls (an open refund's hold and expired credit do not).
                PrepaidBalance.balance_sompi - PrepaidBalance.refund_hold_sompi >= amount,
                or_(PrepaidBalance.expires_at.is_(None), PrepaidBalance.expires_at > func.now()),
            )
            .values(
                balance_sompi=PrepaidBalance.balance_sompi - amount,
                debited_sompi=PrepaidBalance.debited_sompi + amount,
                credit_balance_sompi=PrepaidBalance.credit_balance_sompi - from_credit,
                updated_at=func.now(),
            )
            .returning(PrepaidBalance.id, PrepaidBalance.balance_sompi)
        )
    ).one_or_none()
    if row is None:
        # Nothing was written. Commit (not rollback) so the caller's loaded endpoint is not expired.
        await session.commit()
        return None
    balance_id, balance = row
    debit_id = uuid.uuid4()
    session.add(
        PrepaidDebit(
            id=debit_id,
            balance_id=balance_id,
            merchant_id=endpoint.merchant_id,
            endpoint_id=endpoint.id,
            nonce=nonce,
            payer_address=stored.payer_address,
            amount_sompi=amount,
            credit_sompi=from_credit,
            kas_usd_rate=stored.kas_usd_rate,
            usd_value=None if stored.kas_usd_rate is None else usd_value(amount, stored.kas_usd_rate),
            status=PREPAID_DEBIT_DEBITED,
            request_method=request.method.upper(),
            request_path=stored.path,
            body_hash=None if stored.body_hash == PREPAID_EMPTY_BODY_HASH else stored.body_hash,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    await enqueue_event(
        session,
        merchant_id=endpoint.merchant_id,
        event_type="prepaid.debit",
        data={
            "debit_id": str(debit_id),
            "endpoint_id": str(endpoint.id),
            "endpoint_slug": endpoint.slug,
            "payer_address": stored.payer_address,
            "amount_sompi": str(amount),
            "balance_sompi": str(int(balance)),
            "kas_usd_rate": None if stored.kas_usd_rate is None else format(stored.kas_usd_rate, "f"),
            "request_method": request.method.upper(),
            "request_path": stored.path,
        },
        source_id=str(debit_id),
    )
    await session.commit()
    return debit_id, int(balance)


async def refund_prepaid_debit(
    session: AsyncSession,
    redis: Redis,
    debit_id: uuid.UUID,
    status_code: int | None,
    *,
    orphaned_for_seconds: float | None = None,
) -> int | None:
    """Return a debit to its balance (status refunded) in one transaction; the new balance, or None if it failed.

    Only a `debited` row is refunded, so a refund can never run twice. A store failure is dead-lettered to Redis
    for reconciliation. `orphaned_for_seconds` is for the orphan sweeper: the refund then also needs the row to
    still be in flight (`upstream_status_code IS NULL`) and older than that on the database clock, so a request that
    finished (or is still young) between the sweeper's read and this write is never touched.
    """
    guards = [PrepaidDebit.id == debit_id, PrepaidDebit.status == PREPAID_DEBIT_DEBITED]
    if orphaned_for_seconds is not None:
        guards.append(PrepaidDebit.upstream_status_code.is_(None))
        guards.append(PrepaidDebit.created_at < func.now() - timedelta(seconds=orphaned_for_seconds))
    try:
        row = (
            await session.execute(
                update(PrepaidDebit)
                .where(*guards)
                .values(status=PREPAID_DEBIT_REFUNDED, refunded_at=func.now(), upstream_status_code=status_code)
                .returning(PrepaidDebit.balance_id, PrepaidDebit.amount_sompi, PrepaidDebit.credit_sompi)
            )
        ).one_or_none()
        if row is None:
            await session.rollback()
            return None
        balance_id, amount, from_credit = row
        balance = (
            await session.execute(
                update(PrepaidBalance)
                .where(PrepaidBalance.id == balance_id)
                .values(
                    balance_sompi=PrepaidBalance.balance_sompi + amount,
                    debited_sompi=PrepaidBalance.debited_sompi - amount,
                    # CONTRACT v2.14: the part paid from failed-delivery credit goes back to credit, never to deposit.
                    credit_balance_sompi=PrepaidBalance.credit_balance_sompi + from_credit,
                    updated_at=func.now(),
                )
                .returning(PrepaidBalance.balance_sompi)
            )
        ).scalar_one()
        await session.commit()
        return int(balance)
    except SQLAlchemyError:
        await session.rollback()
        logger.error("could not refund prepaid debit %s", debit_id, exc_info=True)
        payload = json.dumps({"debitId": str(debit_id), "upstreamStatusCode": status_code}, sort_keys=True)
        try:
            await cast(Awaitable[int], redis.lpush(PREPAID_REFUND_DEAD_LETTER_KEY, payload))
        except RedisError:
            logger.error("dead-letter queue unavailable; unrefunded prepaid debit: %s", payload, exc_info=True)
        return None


async def _record_debit_status(session: AsyncSession, debit_id: uuid.UUID, status_code: int) -> None:
    try:
        await session.execute(
            update(PrepaidDebit).where(PrepaidDebit.id == debit_id).values(upstream_status_code=status_code)
        )
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("could not store upstream status for prepaid debit %s", debit_id)


async def _pay_with_prepaid(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    header: str,
) -> Response:
    async def failure(error: str, message: str) -> JSONResponse:
        return await prepaid_only_error(
            endpoint, merchant_address, oracle, error, message, request=request, redis=redis
        )

    try:
        debit = PrepaidDebitHeader.from_header(header)
    except (ValidationError, ValueError):
        return await failure("invalid_payment_header", f"{HEADER_PREPAID_DEBIT} header is malformed")
    nonce = debit.nonce

    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    try:
        stored = await _load_prepaid_challenge(redis, nonce)
    except RedisError:
        logger.exception("prepaid challenge store unavailable")
        return _error(503, "service_unavailable", "prepaid debits are temporarily unavailable")
    try:
        used = (await session.execute(select(PrepaidDebit.id).where(PrepaidDebit.nonce == nonce))).first()
    except SQLAlchemyError:
        logger.exception("prepaid debit lookup failed")
        return _error(503, "service_unavailable", "prepaid store is temporarily unavailable")
    if used is not None:
        return _error(409, "payment_replayed", "this prepaid debit nonce was already used")
    if stored is None or stored.expires_at <= datetime.now(UTC):
        return await failure("payment_expired", "the prepaid challenge is unknown or has expired; request a new one")

    # Bind to the request actually being served: never trust client-supplied copies of these fields.
    actual_path = request_path_and_query(request)
    actual_body_hash = prepaid_body_hash(prepared.body)
    if (
        stored.slug != endpoint.slug
        or stored.merchant_id != endpoint.merchant_id
        or stored.method != method
        or stored.path != actual_path
        or stored.body_hash != actual_body_hash
    ):
        return await failure(
            "invalid_payment_header", "the prepaid challenge was issued for another endpoint, method, path or body"
        )
    if payer_public_key(stored.payer_address) != stored.payer_public_key or not verify_prepaid_signature(
        stored.message(nonce), debit.signature, stored.payer_public_key
    ):
        return await failure(
            "invalid_payment_header", "signature is not a signature by the depositing key over this debit challenge"
        )

    try:
        claimed = bool(await redis.set(prepaid_nonce_lock_key(nonce), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
    except RedisError:
        logger.exception("prepaid replay lock unavailable")
        return _error(503, "service_unavailable", "prepaid replay protection is temporarily unavailable")
    if not claimed:
        return _error(409, "payment_replayed", "this prepaid debit is already being processed")

    try:
        debited = await _debit_balance(session, endpoint, stored, nonce, request)
    except IntegrityError:
        await session.rollback()
        return _error(409, "payment_replayed", "this prepaid debit nonce was already used")
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("prepaid debit could not be stored")
        await _release_prepaid_lock(redis, nonce)
        return _error(503, "service_unavailable", "prepaid store is temporarily unavailable")
    if debited is None:
        await _release_prepaid_lock(redis, nonce)
        return await prepaid_only_error(
            endpoint,
            merchant_address,
            oracle,
            "insufficient_balance",
            "the prepaid balance does not cover this call; deposit more first",
            amount_sompi=stored.amount_sompi,
            request=request,
            redis=redis,
        )
    debit_id, balance = debited
    await _kasrelay_snapshot_prepaid_auth(redis, request, nonce)
    try:
        await redis.getdel(prepaid_challenge_key(nonce))
    except RedisError:
        logger.warning("could not consume prepaid challenge %s; the unique nonce still blocks reuse", nonce)

    metering: tuple[int, int, str] | None = None
    started = time.monotonic()
    try:
        result = await _call_upstream(client, method, prepared)
    except UpstreamFailedError as exc:
        logger.warning("upstream failure for prepaid debit %s: %s", debit_id, exc)
        refunded = await refund_prepaid_debit(session, redis, debit_id, None)
        receipt = _prepaid_receipt_header(
            debit_id,
            nonce,
            stored.amount_sompi,
            balance if refunded is None else refunded,
            PREPAID_DEBIT_DEBITED if refunded is None else PREPAID_DEBIT_REFUNDED,
        )
        return _error(
            502,
            "upstream_error",
            "the upstream API did not return a response"
            + ("; the debit was refunded" if refunded is not None else "; the refund is pending reconciliation"),
            headers={HEADER_PREPAID_RECEIPT: receipt},
        )
    if result.status_code >= 500:
        refunded = await refund_prepaid_debit(session, redis, debit_id, result.status_code)
        status = PREPAID_DEBIT_DEBITED if refunded is None else PREPAID_DEBIT_REFUNDED
        balance = balance if refunded is None else refunded
    elif endpoint.pricing_mode == "metered":
        units, charged = metered_charge(
            endpoint,
            request_bytes=len(prepared.body),
            response_bytes=len(result.body),
            elapsed_seconds=time.monotonic() - started,
        )
        settled = await _settle_metered_debit(session, debit_id, charged, result.status_code)
        if settled is None:
            await _record_debit_status(session, debit_id, result.status_code)
            charged = stored.amount_sompi
        else:
            balance = settled
        status = PREPAID_DEBIT_DEBITED
        metering = (units, charged, endpoint.unit or "")
    else:
        await _record_debit_status(session, debit_id, result.status_code)
        status = PREPAID_DEBIT_DEBITED
    response = _upstream_response(result)
    response.headers[HEADER_PREPAID_RECEIPT] = _prepaid_receipt_header(
        debit_id, nonce, stored.amount_sompi, balance, status, metering
    )
    return _attach_response_hash(response)


async def _pay_with_agent_key(
    request: Request,
    session: AsyncSession,
    client: httpx.AsyncClient,
    oracle: RateProvider,
    endpoint: Endpoint,
    method: str,
    path: str,
    raw_key: str,
) -> Response:
    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    try:
        price_sompi, _ = await quote_endpoint_price(endpoint, oracle)
    except OracleUnavailableError:
        return _error(503, "oracle_unavailable", "price oracle is temporarily unavailable")

    try:
        outcome = await debit_agent_budget_key(
            session,
            raw_key=raw_key,
            endpoint=endpoint,
            price_sompi=price_sompi,
        )
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("agent budget key debit failed")
        return _error(503, "service_unavailable", "agent budget store is temporarily unavailable")

    if isinstance(outcome, AgentBudgetRejection):
        body: dict[str, Any] = {
            "error": outcome.code,
            "code": outcome.code,
            "message": outcome.message,
            **outcome.details,
        }
        return JSONResponse(status_code=outcome.status_code, content=body)

    nonce_hex = outcome.ledger_entry_id.hex
    try:
        result = await _call_upstream(client, method, prepared)
    except UpstreamFailedError as exc:
        logger.warning("upstream failure for agent budget debit %s: %s", outcome.ledger_entry_id, exc)
        refunded = await refund_agent_budget_debit(
            session,
            debit=outcome,
            endpoint_slug=endpoint.slug,
            reason="upstream_error",
        )
        receipt = _prepaid_receipt_header(
            outcome.ledger_entry_id,
            nonce_hex,
            outcome.price_sompi,
            outcome.balance_after_sompi if refunded is None else refunded,
            PREPAID_DEBIT_DEBITED if refunded is None else PREPAID_DEBIT_REFUNDED,
        )
        return _error(
            502,
            "upstream_error",
            "the upstream API did not return a response"
            + ("; the debit was refunded" if refunded is not None else "; the refund is pending reconciliation"),
            headers={HEADER_PREPAID_RECEIPT: receipt},
        )

    balance_after = outcome.balance_after_sompi
    if result.status_code >= 500:
        refunded = await refund_agent_budget_debit(
            session,
            debit=outcome,
            endpoint_slug=endpoint.slug,
            reason=f"upstream_{result.status_code}",
        )
        receipt_status = PREPAID_DEBIT_DEBITED if refunded is None else PREPAID_DEBIT_REFUNDED
        if refunded is not None:
            balance_after = refunded
    else:
        receipt_status = PREPAID_DEBIT_DEBITED

    response = _upstream_response(result)
    response.headers[HEADER_PREPAID_RECEIPT] = _prepaid_receipt_header(
        outcome.ledger_entry_id,
        nonce_hex,
        outcome.price_sompi,
        balance_after,
        receipt_status,
    )
    return _attach_response_hash(response)


async def _release_prepaid_lock(redis: Redis, nonce: str) -> None:
    try:
        await redis.delete(prepaid_nonce_lock_key(nonce))
    except RedisError:
        logger.error("could not release prepaid lock for %s; it expires in %ss", nonce, REPLAY_LOCK_TTL_SECONDS)


# ---------------------------------------------------------------- covenant channels (kasgate-channels-v1, testnet-10)


async def _channel_failure(
    request: Request, redis: Redis, offer: ChannelOffer | None, reason: str, message: str
) -> Response:
    """402 `channel_payment_rejected` with a reason code; each rejection costs one unpaid-rate-limit hit."""
    try:
        await enforce_rate_limit(redis, RATE_LIMIT_UNPAID_PROXY, rate_limit_subject(request))
    except HTTPException as exc:
        return _limit_error(exc)
    return channel_rejection(reason, message, offer)


async def _channel_chain_state(
    engine: PaymentVerifier, script_public_key: str, funding_tx_id: str, output_index: int, *, check_funding: bool
) -> tuple[int, bool]:
    """(virtual DAA score, funding output still unspent), the two node reads made concurrently.

    `check_funding=False` (the row is already closed or refunded; `check_voucher` refuses it) skips the UTXO read.
    Raises the first failure (`PaymentVerificationError` for the node, `ValueError` for a stored script without an
    address) after both reads have finished, so no failure is left unobserved.
    """
    if not check_funding:
        return await engine.virtual_daa_score(), True
    daa, unspent = await asyncio.gather(
        engine.virtual_daa_score(),
        engine.channel_funding_unspent(script_public_key, funding_tx_id, output_index),
        return_exceptions=True,
    )
    if isinstance(daa, BaseException):
        raise daa
    if isinstance(unspent, BaseException):
        raise unspent
    return daa, unspent


async def _pay_with_channel(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    engine: PaymentVerifier,
    endpoint: Endpoint,
    method: str,
    path: str,
    header: str,
) -> Response:
    """Accept one voucher under a row lock (02's `check_voucher`), COMMIT it, then forward.

    Channel red-team finding 5: before the row lock, the channel's funding output is checked in the node's UTXO index
    (one call, concurrent with the virtual DAA read), so a channel that is already closed or refunded on chain gets
    402 `channel_not_open` without waiting for the 60 s watcher. A node failure is 503 (fail closed), like the DAA.
    Finding 6: a rejection on an existing channel quotes that channel's snapshot increment.

    An upstream 5xx or failure never rolls the voucher back. No settlement or prepaid debit is written.
    After a successful commit, a channel-paid kasgate-receipt-v1 is attached (header or trailer); a failed
    sign must not roll the voucher back or change the paid response.
    """
    offer = channel_offer_for(endpoint)
    slug = endpoint.slug
    if not channels_accepted_on(endpoint):
        return await _channel_failure(
            request, redis, offer, "channels_disabled", "channels are not enabled on this endpoint"
        )
    try:
        voucher = decode_voucher_header(header)
    except ChannelError as exc:
        return await _channel_failure(request, redis, offer, exc.code, exc.detail)
    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)
    try:
        funding = (
            await session.execute(
                select(
                    Channel.slug,
                    Channel.script_public_key,
                    Channel.funding_tx_id,
                    Channel.output_index,
                    Channel.price_sompi,
                    Channel.status,
                ).where(Channel.covenant_id == voucher.covenant_id)
            )
        ).one_or_none()
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("channel lookup failed")
        return _error(503, "service_unavailable", "channel store is temporarily unavailable")
    if funding is None or funding.slug != slug:
        await session.rollback()
        return await _channel_failure(
            request, redis, offer, "channel_not_found", "no channel with this covenant_id for this endpoint"
        )
    try:
        current_daa, unspent = await _channel_chain_state(
            engine,
            funding.script_public_key,
            funding.funding_tx_id,
            funding.output_index,
            check_funding=funding.status is ChannelStatus.OPEN,
        )
    except PaymentVerificationError as exc:
        await session.rollback()
        logger.warning("channel voucher: node unavailable: %s", exc.message)
        return _error(503, "rpc_unavailable", "the Kaspa node is temporarily unavailable")
    except ValueError:
        await session.rollback()
        logger.exception("channel voucher: stored script of %s has no address", voucher.covenant_id)
        return _error(503, "service_unavailable", "channel store is temporarily unavailable")
    if not unspent:
        await session.rollback()
        return await _channel_failure(
            request,
            redis,
            channel_snapshot_offer(offer, funding.price_sompi),
            "channel_not_open",
            "the channel's funding output is already spent on chain (closed or refunded)",
        )

    try:
        channel = (
            await session.execute(select(Channel).where(Channel.covenant_id == voucher.covenant_id).with_for_update())
        ).scalar_one_or_none()
        if channel is None or channel.slug != slug:
            await session.rollback()
            return await _channel_failure(
                request, redis, offer, "channel_not_found", "no channel with this covenant_id for this endpoint"
            )
        try:
            accepted = await asyncio.to_thread(
                check_voucher, snapshot_of(channel), voucher, channel.price_sompi, current_daa
            )
        except VoucherRejected as exc:
            snapshot_offer = channel_snapshot_offer(offer, channel.price_sompi)
            await session.rollback()
            return await _channel_failure(request, redis, snapshot_offer, exc.code, exc.detail)
        channel.last_sequence = accepted.sequence
        channel.last_settled_sompi = accepted.settled_sompi
        channel.last_voucher_sig = accepted.sig
        # kasgate-private-402-v1 (L-A): a channel of a private endpoint forwards its own private_hd_index upstream.
        private_index = channel.private_hd_index
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("channel voucher could not be stored")
        return _error(503, "service_unavailable", "channel store is temporarily unavailable")

    prepared = _with_private_index(prepared, private_index)
    request.state.channel_receipt = {
        "channel_id": voucher.covenant_id,
        "sequence": accepted.sequence,
        "settled_sompi": accepted.settled_sompi,
    }
    try:
        result = await _call_upstream(client, method, prepared)
    except UpstreamFailedError as exc:
        logger.warning("upstream failure for channel %s seq %s: %s", voucher.covenant_id, voucher.sequence, exc)
        return _error(502, "upstream_error", "the upstream API did not return a response; the voucher stays accepted")
    response = _upstream_response(result)
    return response


# ---------------------------------------------------------------- free trial calls (CONTRACT v2.12)

TRIAL_CHALLENGE_PREFIX: Final = "kasgate:trial:challenge:"
TRIAL_NONCE_LOCK_PREFIX: Final = "kasgate:trial:noncelock:"
TRIAL_REFUND_DEAD_LETTER_KEY: Final = "kasgate:deadletter:trial-refunds"


def trial_challenge_key(nonce: str) -> str:
    return f"{TRIAL_CHALLENGE_PREFIX}{nonce}"


def trial_nonce_lock_key(nonce: str) -> str:
    return f"{TRIAL_NONCE_LOCK_PREFIX}{nonce}"


def trial_offer_for(endpoint: Endpoint) -> TrialOffer | None:
    """The trial offer advertised on a 402 from `endpoint`, or None when it has no free trial calls."""
    if endpoint.free_trial_calls <= 0:
        return None
    base = get_settings().public_base_url
    return TrialOffer(
        freeTrialCalls=endpoint.free_trial_calls,
        challengeUrl=f"{base}/v1/trials/challenge",
        statusUrl=f"{base}/v1/trials/status?slug={endpoint.slug}",
    )


def trial_offer_header(endpoint: Endpoint) -> str | None:
    """The X-KasGate-Trial-Offer value for a 402 from `endpoint`, or None when it has no free trial calls."""
    offer = trial_offer_for(endpoint)
    return None if offer is None else offer.to_header()


def with_trial_offer(response: Response, endpoint: Endpoint) -> Response:
    """Advertise the endpoint's free trial on a 402 (header + additive JSON `trial`; no-op otherwise)."""
    if response.status_code != 402:
        return response
    offer = trial_offer_for(endpoint)
    if offer is None:
        return response
    response.headers[HEADER_TRIAL_OFFER] = offer.to_header()
    if not isinstance(response, JSONResponse) or not response.body:
        return response
    try:
        payload = json.loads(bytes(response.body))
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
        return response
    if not isinstance(payload, dict) or "trial" in payload:
        return response
    payload["trial"] = offer.model_dump(mode="json")
    # Copy every header occurrence: a dict would collapse repeated headers such as the two
    # WWW-Authenticate: Payment challenges (intent="charge" and intent="session").
    rebuilt = JSONResponse(status_code=response.status_code, content=payload)
    # Starlette response headers are MutableHeaders: read the raw list, which keeps repeated names.
    for raw_name, raw_value in response.headers.raw:
        name = raw_name.decode("latin-1")
        # JSONResponse sets its own content-type; content-length is recomputed for the new body.
        if name.lower() in {"content-length", "content-type"}:
            continue
        rebuilt.headers.append(name, raw_value.decode("latin-1"))
    return rebuilt


@dataclass(frozen=True)
class StoredTrialChallenge:
    slug: str
    endpoint_id: uuid.UUID
    merchant_id: uuid.UUID
    payer_address: str
    payer_public_key: str
    method: str
    path: str
    body_hash: str
    expires_at: datetime

    def message(self, nonce: str) -> str:
        return build_trial_call_message(
            domain=auth_domain(),
            address=self.payer_address,
            merchant_id=self.merchant_id,
            slug=self.slug,
            method=self.method,
            path=self.path,
            body_hash=self.body_hash,
            nonce=nonce,
            expires_at=self.expires_at,
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "slug": self.slug,
                "endpointId": str(self.endpoint_id),
                "merchantId": str(self.merchant_id),
                "payerAddress": self.payer_address,
                "payerPublicKey": self.payer_public_key,
                "method": self.method,
                "path": self.path,
                "bodyHash": self.body_hash,
                "expiresAt": self.expires_at.isoformat(),
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> "StoredTrialChallenge":
        data = json.loads(raw)
        expires_at = datetime.fromisoformat(data["expiresAt"])
        public_key = data["payerPublicKey"]
        if expires_at.tzinfo is None or not re.fullmatch(r"[0-9a-f]{64}", public_key):
            raise ValueError("stored trial challenge is malformed")
        return cls(
            slug=str(data["slug"]),
            endpoint_id=uuid.UUID(data["endpointId"]),
            merchant_id=uuid.UUID(data["merchantId"]),
            payer_address=str(data["payerAddress"]),
            payer_public_key=public_key,
            method=str(data["method"]),
            path=str(data["path"]),
            body_hash=str(data["bodyHash"]),
            expires_at=expires_at,
        )


async def _load_trial_challenge(redis: Redis, nonce: str) -> StoredTrialChallenge | None:
    raw = await redis.get(trial_challenge_key(nonce))
    if raw is None:
        return None
    try:
        return StoredTrialChallenge.from_json(raw)
    except (ValueError, KeyError, TypeError):
        logger.error("stored trial challenge %s is unreadable", nonce, exc_info=True)
        return None


def utc_today() -> date:
    return datetime.now(UTC).date()


async def trial_daily_calls(session: AsyncSession, endpoint_id: uuid.UUID) -> int:
    calls = (
        await session.execute(
            select(TrialDailyCount.calls).where(
                TrialDailyCount.endpoint_id == endpoint_id, TrialDailyCount.day == utc_today()
            )
        )
    ).scalar_one_or_none()
    return 0 if calls is None else int(calls)


async def trial_calls_used(session: AsyncSession, endpoint_id: uuid.UUID, public_key: str) -> int:
    used = (
        await session.execute(
            select(TrialUsage.calls_used).where(
                TrialUsage.endpoint_id == endpoint_id, TrialUsage.payer_public_key == public_key
            )
        )
    ).scalar_one_or_none()
    return 0 if used is None else int(used)


@dataclass(frozen=True)
class TrialUse:
    call_id: uuid.UUID
    calls_used: int
    limit: int

    @property
    def remaining(self) -> int:
        return max(self.limit - self.calls_used, 0)


async def _use_trial(
    session: AsyncSession, endpoint: Endpoint, stored: StoredTrialChallenge, nonce: str, request: Request
) -> TrialUse | None:
    """ONE transaction: per-key count (conditional UPDATE under the row lock), the endpoint's daily cap (conditional
    upsert), the trial_calls row (unique nonce) and the trial.used outbox event. None = per-key or daily limit
    reached; nothing is written then. Raises IntegrityError for a used nonce, SQLAlchemyError when the store fails.
    """
    limit = endpoint.free_trial_calls
    cap = endpoint.trial_daily_cap
    if limit <= 0:
        return None
    await session.execute(
        pg_insert(TrialUsage)
        .values(
            id=uuid.uuid4(),
            endpoint_id=endpoint.id,
            merchant_id=endpoint.merchant_id,
            payer_address=stored.payer_address,
            payer_public_key=stored.payer_public_key,
            calls_used=0,
        )
        .on_conflict_do_nothing(index_elements=[TrialUsage.endpoint_id, TrialUsage.payer_public_key])
    )
    usage = (
        await session.execute(
            update(TrialUsage)
            .where(
                TrialUsage.endpoint_id == endpoint.id,
                TrialUsage.payer_public_key == stored.payer_public_key,
                TrialUsage.calls_used < limit,
            )
            .values(calls_used=TrialUsage.calls_used + 1, updated_at=func.now())
            .returning(TrialUsage.id, TrialUsage.calls_used)
        )
    ).one_or_none()
    if usage is None:
        await _undo_trial(session, endpoint)
        return None
    usage_id, calls_used = usage
    today_insert = pg_insert(TrialDailyCount).values(endpoint_id=endpoint.id, day=utc_today(), calls=1)
    daily = (
        await session.execute(
            today_insert.on_conflict_do_update(
                index_elements=[TrialDailyCount.endpoint_id, TrialDailyCount.day],
                set_={"calls": TrialDailyCount.calls + 1},
                where=TrialDailyCount.calls < cap,
            ).returning(TrialDailyCount.calls)
        )
    ).scalar_one_or_none()
    if daily is None:
        await _undo_trial(session, endpoint)
        return None
    call_id = uuid.uuid4()
    session.add(
        TrialCall(
            id=call_id,
            usage_id=usage_id,
            endpoint_id=endpoint.id,
            merchant_id=endpoint.merchant_id,
            nonce=nonce,
            payer_address=stored.payer_address,
            status=TRIAL_CALL_USED,
            request_method=request.method.upper(),
            request_path=stored.path,
            body_hash=None if stored.body_hash == PREPAID_EMPTY_BODY_HASH else stored.body_hash,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    await enqueue_event(
        session,
        merchant_id=endpoint.merchant_id,
        event_type="trial.used",
        data={
            "trial_call_id": str(call_id),
            "endpoint_id": str(endpoint.id),
            "endpoint_slug": endpoint.slug,
            "payer_address": stored.payer_address,
            "calls_used": int(calls_used),
            "free_trial_calls": limit,
            "remaining": max(limit - int(calls_used), 0),
            "request_method": request.method.upper(),
            "request_path": stored.path,
        },
        source_id=str(call_id),
    )
    await session.commit()
    return TrialUse(call_id=call_id, calls_used=int(calls_used), limit=limit)


async def _undo_trial(session: AsyncSession, endpoint: Endpoint) -> None:
    """Discard a partly written trial use, then reload the endpoint (a rollback expires every loaded row)."""
    await session.rollback()
    await session.refresh(endpoint)


async def refund_trial_call(session: AsyncSession, redis: Redis, call_id: uuid.UUID, status_code: int | None) -> bool:
    """Give an unanswered (no response or 5xx) trial call back to the buyer key. Only a `used` row is refunded, so a
    refund can never run twice. The endpoint's daily counter is not refunded. Failures are dead-lettered."""
    try:
        usage_id = (
            await session.execute(
                update(TrialCall)
                .where(TrialCall.id == call_id, TrialCall.status == TRIAL_CALL_USED)
                .values(status=TRIAL_CALL_REFUNDED, refunded_at=func.now(), upstream_status_code=status_code)
                .returning(TrialCall.usage_id)
            )
        ).scalar_one_or_none()
        if usage_id is None:
            await session.rollback()
            return False
        await session.execute(
            update(TrialUsage)
            .where(TrialUsage.id == usage_id, TrialUsage.calls_used > 0)
            .values(calls_used=TrialUsage.calls_used - 1, updated_at=func.now())
        )
        await session.commit()
        return True
    except SQLAlchemyError:
        await session.rollback()
        logger.error("could not refund trial call %s", call_id, exc_info=True)
        payload = json.dumps({"trialCallId": str(call_id), "upstreamStatusCode": status_code}, sort_keys=True)
        try:
            await cast(Awaitable[int], redis.lpush(TRIAL_REFUND_DEAD_LETTER_KEY, payload))
        except RedisError:
            logger.error("dead-letter queue unavailable; unrefunded trial call: %s", payload, exc_info=True)
        return False


async def _record_trial_status(session: AsyncSession, call_id: uuid.UUID, status_code: int) -> None:
    try:
        await session.execute(update(TrialCall).where(TrialCall.id == call_id).values(upstream_status_code=status_code))
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("could not store upstream status for trial call %s", call_id)


def _trial_state_headers(use: TrialUse, nonce: str, status: str) -> dict[str, str]:
    remaining = use.remaining if status == TRIAL_CALL_USED else min(use.remaining + 1, use.limit)
    return {
        HEADER_TRIAL_LIMIT: str(use.limit),
        HEADER_TRIAL_REMAINING: str(remaining),
        HEADER_TRIAL_RECEIPT: TrialReceipt(
            trialCallId=use.call_id,
            nonce=nonce,
            limit=use.limit,
            remaining=remaining,
            status="refunded" if status == TRIAL_CALL_REFUNDED else "used",
        ).to_header(),
    }


async def trial_payment_error(
    request: Request,
    redis: Redis,
    endpoint: Endpoint,
    merchant_address: str,
    oracle: RateProvider,
    error: str,
    message: str,
    *,
    remaining: int | None = None,
) -> Response:
    """A failed trial call answers with the endpoint's normal 402 (fresh on-chain challenge, or the prepaid offer on
    a prepaid-only endpoint) so the buyer can pay straight away."""
    if endpoint.prepaid_only:
        response: Response = await prepaid_only_error(
            endpoint, merchant_address, oracle, error, message, request=request, redis=redis
        )
    else:
        response = await _challenge_error(request, redis, endpoint, merchant_address, oracle, error, message)
    if remaining is not None:
        response.headers[HEADER_TRIAL_REMAINING] = str(remaining)
    return with_trial_offer(response, endpoint) if remaining is None or remaining > 0 else response


async def _pay_with_trial(
    request: Request,
    session: AsyncSession,
    redis: Redis,
    client: httpx.AsyncClient,
    oracle: RateProvider,
    endpoint: Endpoint,
    merchant_address: str,
    method: str,
    path: str,
    header: str,
) -> Response:
    async def failure(error: str, message: str, remaining: int | None = None) -> Response:
        return await trial_payment_error(
            request, redis, endpoint, merchant_address, oracle, error, message, remaining=remaining
        )

    try:
        trial = TrialCallHeader.from_header(header)
    except (ValidationError, ValueError):
        return await failure("invalid_payment_header", f"{HEADER_TRIAL_CALL} header is malformed")
    nonce = trial.nonce

    try:
        prepared = await _prepare_upstream(request, endpoint, path)
    except RequestRejectedError as exc:
        return _error(exc.status_code, exc.error, exc.message)

    try:
        await enforce_rate_limit(redis, RATE_LIMIT_TRIAL_CALLS, rate_limit_subject(request))
    except HTTPException as exc:
        return _limit_error(exc)

    try:
        stored = await _load_trial_challenge(redis, nonce)
    except RedisError:
        logger.exception("trial challenge store unavailable")
        return _error(503, "service_unavailable", "free trial calls are temporarily unavailable")
    try:
        used = (await session.execute(select(TrialCall.id).where(TrialCall.nonce == nonce))).first()
    except SQLAlchemyError:
        logger.exception("trial call lookup failed")
        return _error(503, "service_unavailable", "trial store is temporarily unavailable")
    if used is not None:
        return _error(409, "payment_replayed", "this trial nonce was already used")
    if stored is None or stored.expires_at <= datetime.now(UTC):
        return await failure("payment_expired", "the trial challenge is unknown or has expired; request a new one")

    actual_path = request_path_and_query(request)
    actual_body_hash = prepaid_body_hash(prepared.body)
    if (
        stored.slug != endpoint.slug
        or stored.endpoint_id != endpoint.id
        or stored.merchant_id != endpoint.merchant_id
        or stored.method != method
        or stored.path != actual_path
        or stored.body_hash != actual_body_hash
    ):
        return await failure(
            "invalid_payment_header", "the trial challenge was issued for another endpoint, method, path or body"
        )
    if payer_public_key(stored.payer_address) != stored.payer_public_key or not verify_prepaid_signature(
        stored.message(nonce), trial.signature, stored.payer_public_key
    ):
        return await failure("invalid_payment_header", "signature is not a signature by the payer key over this trial")

    try:
        claimed = bool(await redis.set(trial_nonce_lock_key(nonce), "1", nx=True, ex=REPLAY_LOCK_TTL_SECONDS))
    except RedisError:
        logger.exception("trial replay lock unavailable")
        return _error(503, "service_unavailable", "trial replay protection is temporarily unavailable")
    if not claimed:
        return _error(409, "payment_replayed", "this trial call is already being processed")

    try:
        use = await _use_trial(session, endpoint, stored, nonce, request)
    except IntegrityError:
        await session.rollback()
        return _error(409, "payment_replayed", "this trial nonce was already used")
    except SQLAlchemyError:
        await session.rollback()
        logger.exception("trial call could not be stored")
        await _release_trial_lock(redis, nonce)
        return _error(503, "service_unavailable", "trial store is temporarily unavailable")
    if use is None:
        await _release_trial_lock(redis, nonce)
        return await failure(
            "trial_exhausted", "no free trial calls are left for this key on this endpoint today; pay instead", 0
        )
    try:
        await redis.getdel(trial_challenge_key(nonce))
    except RedisError:
        logger.warning("could not consume trial challenge %s; the unique nonce still blocks reuse", nonce)

    try:
        result = await _call_upstream(client, method, prepared)
    except UpstreamFailedError as exc:
        logger.warning("upstream failure for trial call %s: %s", use.call_id, exc)
        refunded = await refund_trial_call(session, redis, use.call_id, None)
        state = TRIAL_CALL_REFUNDED if refunded else TRIAL_CALL_USED
        return _error(
            502,
            "upstream_error",
            "the upstream API did not return a response"
            + ("; the trial call was given back" if refunded else "; the trial call is pending reconciliation"),
            headers=_trial_state_headers(use, nonce, state),
        )
    if result.status_code >= 500:
        refunded = await refund_trial_call(session, redis, use.call_id, result.status_code)
        state = TRIAL_CALL_REFUNDED if refunded else TRIAL_CALL_USED
    else:
        await _record_trial_status(session, use.call_id, result.status_code)
        state = TRIAL_CALL_USED
    response = _upstream_response(result)
    for name, value in _trial_state_headers(use, nonce, state).items():
        response.headers[name] = value
    return _attach_response_hash(response)


async def _release_trial_lock(redis: Redis, nonce: str) -> None:
    try:
        await redis.delete(trial_nonce_lock_key(nonce))
    except RedisError:
        logger.error("could not release trial lock for %s; it expires in %ss", nonce, REPLAY_LOCK_TTL_SECONDS)
