"""kasgate-channels-v1 gateway half (testnet-10 only): routes, merchant API, 402 entry and 02's store/hook seams.

The gateway holds no keys, never signs and never submits a channel transaction. Params, open verification, voucher
decoding and checks, close-by math and the spend watcher come from 02's `app.channels`; this module wires them to the
`channels` table, `app.webhooks` and the HTTP API. The voucher payment path itself lives in `app.proxy`.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Final, Literal, cast

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent_listings import buyer_visible_listing
from app.bip340 import tagged_hash, verify_schnorr
from app.channels import (
    ChainLookup,
    ChannelError,
    ChannelNode,
    ChannelOpenIn,
    ChannelSnapshot,
    CloseBy,
    OpenChannelRef,
    VoucherIn,
    VoucherRejected,
    channel_increment_sompi,
    channel_params,
    check_voucher,
    closable,
    close_by,
    close_fee,
    recorded_channel_close_fee_bps,
    verify_open,
)
from app.channels.voucher import CLOSE_FEE_BPS, FEE_FLOOR_SOMPI, MAX_SCRIPT_INT, ChannelNetwork
from app.config import get_settings
from app.deps import PaymentVerifier, get_db_session, get_engine, get_redis
from app.fees import MIN_VAULT_CLOSE_SOMPI
from app.models import Channel, ChannelStatus, Endpoint, Merchant, PriceCurrency
from app.payments import PaymentVerificationError
from app.private_hd import (
    PrivateAddressError,
    allocate_derived_address,
    bind_channel_params,
    drop_channel_binding,
    load_channel_binding,
    merchant_key_matches,
)
from app.schemas import IDEMPOTENCY_KEY_RE, ChannelOffer
from app.security import RATE_LIMIT_UNPAID_PROXY, get_current_merchant, limit_by_ip
from app.webhooks import enqueue_event

logger = logging.getLogger(__name__)

SAFETY_MARGIN_DAA: Final = 36_000
CHANNEL_REJECTED: Final = "channel_payment_rejected"

Hex64 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Sompi = Annotated[StrictInt, Field(ge=0)]

# kasgate-channel-open-v1 (channel red-team finding 1): the buyer signs the registration of its funded channel.
OPEN_TAG: Final = "KasGate-Channel-Open-v1"
OPEN_DOMAIN: Final = "kasgate-channel-open-v1"
OPEN_SIGNATURE_INVALID: Final = "channel_open_signature_invalid"
_OPEN_SIG_RE: Final = re.compile(r"^[0-9a-f]{128}$")


class ChannelOpenRequest(ChannelOpenIn):
    """Body of POST /v1/channels: the `ChannelOpenIn` plus the buyer's registration signature and a price pin.

    `buyer_sig` (128 lowercase hex, BIP-340 by `buyer_pubkey` over `channel_open_digest`) is declared optional only
    so that a missing or malformed signature gets the route's 422 `channel_open_signature_invalid` instead of a
    generic validation error; the route refuses every request without a valid one. `expected_price_sompi` is the
    price the buyer saw in GET /v1/channels/params; it is not signed.
    """

    buyer_sig: Annotated[StrictStr, Field(max_length=1024)] | None = None
    expected_price_sompi: Annotated[StrictInt, Field(ge=1, le=MAX_SCRIPT_INT)] | None = None
    first_voucher: VoucherIn | None = None
    idempotency_key: Annotated[StrictStr, Field(pattern=IDEMPOTENCY_KEY_RE)] | None = None


def channel_open_network() -> str:
    """The network line of the open message: `testnet-10` (channels refuse to start on any other network)."""
    return get_settings().kaspa_network.removeprefix("kaspa:")


def channel_open_message(
    *,
    network: str,
    slug: str,
    funding_txid: str,
    output_index: int,
    buyer_pubkey: str,
    capacity_sompi: int,
    merchant_pubkey: str | None,
) -> bytes:
    """The eight LF-joined lines the buyer signs (no trailing LF): domain, network, slug, funding_txid, output_index,
    buyer_pubkey, capacity_sompi and merchant_pubkey exactly as the request sent it (an EMPTY line when absent).

    `ValueError` if any field would contain a line break (the request schema already rules that out for every field
    but the slug, and a slug with one matches no endpoint).
    """
    lines = (
        OPEN_DOMAIN,
        network,
        slug,
        funding_txid,
        str(output_index),
        buyer_pubkey,
        str(capacity_sompi),
        "" if merchant_pubkey is None else merchant_pubkey,
    )
    if any("\n" in line or "\r" in line for line in lines):
        raise ValueError("a channel open field contains a line break")
    return "\n".join(lines).encode("utf-8")


def channel_open_digest(
    *,
    network: str,
    slug: str,
    funding_txid: str,
    output_index: int,
    buyer_pubkey: str,
    capacity_sompi: int,
    merchant_pubkey: str | None,
) -> bytes:
    """`SHA256(SHA256(tag) || SHA256(tag) || message)`, tag `KasGate-Channel-Open-v1` (same construction as vouchers,
    distinct tag, so a registration signature can never be replayed as a voucher)."""
    message = channel_open_message(
        network=network,
        slug=slug,
        funding_txid=funding_txid,
        output_index=output_index,
        buyer_pubkey=buyer_pubkey,
        capacity_sompi=capacity_sompi,
        merchant_pubkey=merchant_pubkey,
    )
    return tagged_hash(OPEN_TAG, message)


def open_signature_valid(body: ChannelOpenRequest) -> bool:
    """True only for a well-formed `buyer_sig` by `buyer_pubkey` over this request's fields, `merchant_pubkey` as
    sent (checked before any derived key is resolved or substituted)."""
    if body.buyer_sig is None or _OPEN_SIG_RE.fullmatch(body.buyer_sig) is None:
        return False
    try:
        digest = channel_open_digest(
            network=channel_open_network(),
            slug=body.slug,
            funding_txid=body.funding_txid,
            output_index=body.output_index,
            buyer_pubkey=body.buyer_pubkey,
            capacity_sompi=body.capacity_sompi,
            merchant_pubkey=body.merchant_pubkey,
        )
    except ValueError:
        return False
    return verify_schnorr(digest, bytes.fromhex(body.buyer_pubkey), bytes.fromhex(body.buyer_sig))


def channels_enabled() -> bool:
    """The process-wide CHANNELS_ENABLED setting (testnet-10 only)."""
    return get_settings().channels_enabled


def channels_accepted_on(endpoint: Endpoint) -> bool:
    """True only when the global flag and this endpoint's explicit opt-in are both on.

    kasgate-private-402-v1: no Private 402 endpoint takes channels yet. The per-channel derived merchant key (Phase 4A
    PR 3) needs `merchant_pubkey` on POST /v1/channels, which the current Python and JS ChannelBuyer do not send, so a
    buyer would fund the covenant and then get 422. Channels stay off on private endpoints until both SDKs send it;
    the per-channel derivation stays in the code behind this refusal.
    """
    if endpoint.private_402_enabled:
        return False
    return channels_enabled() and endpoint.channels_enabled


def channel_beta_capacity_cap_sompi() -> int | None:
    """The Mainnet Beta channel capacity cap in sompi, or None when CHANNEL_BETA_MAX_CAPACITY_SOMPI is 0 (disabled)."""
    cap = get_settings().channel_beta_max_capacity_sompi
    return cap if cap > 0 else None


def channel_capacity_over_beta_cap(capacity_sompi: int) -> bool:
    """True when `capacity_sompi` is above the beta cap (a capacity exactly at the cap passes)."""
    cap = channel_beta_capacity_cap_sompi()
    return cap is not None and capacity_sompi > cap


CHANNEL_CLOSE_FEE_BPS_HEADER: Final = "X-KasGate-Channel-Close-Fee-Bps"
CHANNEL_CLOSE_FEE_FLOOR_HEADER: Final = "X-KasGate-Channel-Close-Fee-Floor-Sompi"
CHANNEL_MAX_CAPACITY_HEADER: Final = "X-KasGate-Channel-Max-Capacity-Sompi"


def channel_beta_limit_headers() -> dict[str, str]:
    """Response headers of GET /v1/channels/params: the on-chain close fee of the covenant new channels open on
    (100 bps, floor 0.2 KAS, the GateKeeper rate) and the beta capacity cap in sompi (`0` = cap disabled). Headers keep
    the JSON body exactly ChannelParamsOut."""
    cap = channel_beta_capacity_cap_sompi()
    return {
        CHANNEL_CLOSE_FEE_BPS_HEADER: str(CLOSE_FEE_BPS),
        CHANNEL_CLOSE_FEE_FLOOR_HEADER: str(FEE_FLOOR_SOMPI),
        CHANNEL_MAX_CAPACITY_HEADER: str(cap if cap is not None else 0),
    }


def vault_closable(settled_sompi: int, close_fee_bps: int = CLOSE_FEE_BPS) -> bool:
    """The contract rule (`closable`) AND the fee-schedule minimum vault close (0.41 KAS, app.fees)."""
    return settled_sompi >= MIN_VAULT_CLOSE_SOMPI and closable(settled_sompi, close_fee_bps)


def min_closable_settled_sompi(close_fee_bps: int = CLOSE_FEE_BPS) -> int:
    """Smallest settled_sompi the gateway reports as closable: the contract minimum derived from `close_fee` (0.4 KAS
    under the current floor, at 100 and at 150 bps), raised to the fee-schedule minimum vault close (0.41 KAS)."""
    return max(_contract_min_closable_settled_sompi(close_fee_bps), MIN_VAULT_CLOSE_SOMPI)


def _contract_min_closable_settled_sompi(close_fee_bps: int = CLOSE_FEE_BPS) -> int:
    """Smallest settled_sompi for which `closable` is true, derived from `close_fee` (not a literal 0.4 KAS)."""
    fee_floor = close_fee(0, close_fee_bps)
    lo, hi = fee_floor, fee_floor * 4
    while not closable(hi, close_fee_bps):
        hi *= 2
    while lo < hi:
        mid = (lo + hi) // 2
        if closable(mid, close_fee_bps):
            hi = mid
        else:
            lo = mid + 1
    return lo


def channel_close_fee_bps(channel: Channel) -> int:
    """Close fee rate of a recorded channel's covenant: 100 bps (opened on `channel.sil`) or 150 bps (opened on the
    earlier 1.5 % covenant), recognised from the row's script public key snapshot (see `app.channels.params`)."""
    return recorded_channel_close_fee_bps(
        get_settings(),
        script_public_key=channel.script_public_key,
        buyer_pubkey=channel.buyer_pubkey,
        merchant_pubkey=channel.merchant_pubkey,
        timeout_daa=channel.timeout_daa,
    )


def snapshot_of(channel: Channel) -> ChannelSnapshot:
    """The ChannelSnapshot of the (locked) row, with the close fee rate of the channel's own covenant."""
    return ChannelSnapshot(
        covenant_id=channel.covenant_id,
        buyer_pubkey=channel.buyer_pubkey,
        capacity_sompi=channel.capacity_sompi,
        open_daa=channel.open_daa,
        timeout_daa=channel.timeout_daa,
        last_sequence=channel.last_sequence,
        last_settled_sompi=channel.last_settled_sompi,
        status=channel.status.value,
        close_fee_bps=channel_close_fee_bps(channel),
    )


def channel_offer_for(endpoint: Endpoint) -> ChannelOffer | None:
    """The kasgate-channel-v1 `accepts` entry, only when both flags are on and the endpoint has a fixed KAS price."""
    if not channels_accepted_on(endpoint):
        return None
    if (
        endpoint.price_currency is not PriceCurrency.KAS
        or endpoint.pricing_mode != "flat"
        or endpoint.prepaid_only
        or not endpoint.price_sompi
    ):
        return None
    increment = channel_increment_sompi(endpoint)
    if increment is None or increment <= 0:
        return None
    return ChannelOffer(price_sompi=increment, params_url=f"/v1/channels/params?slug={endpoint.slug}")


def listing_channel_price_sompi(endpoint: Endpoint) -> int | None:
    """Effective channel increment when the endpoint is channel-eligible, otherwise null."""
    offer = channel_offer_for(endpoint)
    return None if offer is None else offer.price_sompi


def channel_snapshot_offer(offer: ChannelOffer | None, snapshot_price_sompi: int) -> ChannelOffer | None:
    """The `accepts` entry of a rejection on an EXISTING channel: that channel's snapshot increment (what its next
    voucher must add), not the endpoint's current price for new channels. None when the endpoint offers no channels."""
    if offer is None:
        return None
    return ChannelOffer(price_sompi=snapshot_price_sompi, params_url=offer.params_url)


def channel_rejection(reason: str, message: str, offer: ChannelOffer | None) -> JSONResponse:
    content: dict[str, object] = {"error": CHANNEL_REJECTED, "reason": reason, "message": message}
    if offer is not None:
        content["accepts"] = [offer.model_dump(mode="json")]
    return JSONResponse(status_code=402, content=content)


# ---------------------------------------------------------------- public routes: params and open

router = APIRouter(prefix="/v1", tags=["channels"])
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]


def _disabled(endpoint: Endpoint | None = None) -> JSONResponse:
    if endpoint is not None and channels_enabled() and not endpoint.channels_enabled:
        message = "this endpoint has not enabled channels"
    else:
        message = "channels are not enabled on this gateway"
    return JSONResponse(status_code=404, content={"error": "channels_disabled", "message": message})


def _channel_error(exc: ChannelError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content={"error": exc.code, "message": exc.detail})


async def _listed_endpoint(session: AsyncSession, slug: str) -> tuple[Endpoint, str] | None:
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
    return None if row is None or row[1] is None else (row[0], row[1])


def _not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "endpoint_not_found", "message": "no such endpoint"})


def _unavailable(error: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=503, content={"error": error, "message": message}, headers={"Retry-After": "5"})


@router.get("/channels/params", dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))])
async def get_channel_params(
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    slug: Annotated[str, Query(min_length=1, max_length=64)],
) -> JSONResponse:
    """Channel params. For a Private 402 endpoint every call allocates the next HD index and returns that child's
    x-only key as `merchant_pubkey` (never the index); the key -> index binding waits in Redis for POST /v1/channels."""
    found = await _listed_endpoint(session, slug)
    if found is None:
        return _not_found()
    endpoint, payout_address = found
    if not channels_accepted_on(endpoint):
        return _disabled(endpoint)
    if not endpoint.private_402_enabled:
        try:
            params = channel_params(endpoint, payout_address, get_settings())
        except ChannelError as exc:
            return _channel_error(exc)
        return JSONResponse(content=params.model_dump(mode="json"), headers=channel_beta_limit_headers())
    try:
        channel_params(endpoint, payout_address, get_settings())  # same refusals before an index is spent
    except ChannelError as exc:
        return _channel_error(exc)
    try:
        derived = await allocate_derived_address(endpoint)
    except PrivateAddressError as exc:
        return _unavailable(exc.error, exc.message)
    try:
        await bind_channel_params(redis, endpoint.slug, derived)
    except RedisError:
        logger.exception("channel params binding store unavailable")
        return _unavailable("service_unavailable", "channel params are temporarily unavailable")
    params = channel_params(endpoint, payout_address, get_settings(), merchant_pubkey=derived.xonly_pubkey)
    return JSONResponse(
        content=params.model_dump(mode="json"),
        headers={"Cache-Control": "no-store", **channel_beta_limit_headers()},
    )


def get_channel_lookup(request: Request) -> ChainLookup:
    return cast(ChainLookup, request.app.state.channel_lookup)


def _signature_invalid() -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": OPEN_SIGNATURE_INVALID,
            "message": "buyer_sig must be the buyer_pubkey's BIP-340 signature of the kasgate-channel-open-v1 message",
        },
    )


def _channel_exists(channel: Channel, caller_buyer_pubkey: str) -> JSONResponse:
    """409 for an already recorded channel.

    The recorded slug and snapshot price are added (ONLY those two, so the buyer can tell its own registration from one
    under another slug or price; GET /v1/merchant/channels/{id} needs merchant auth) only when the request's signed
    `buyer_pubkey` is the recorded channel's. Anyone else gets the plain body, so a probe with another key cannot map a
    funding outpoint to the slug (Private 402) or the price it is recorded under.
    """
    content: dict[str, object] = {"error": "channel_exists", "message": "this channel is already recorded"}
    if channel.buyer_pubkey == caller_buyer_pubkey:
        content["slug"] = channel.slug
        content["price_sompi"] = channel.price_sompi
    return JSONResponse(status_code=409, content=content)


async def _recorded_channel(session: AsyncSession, funding_txid: str, output_index: int) -> Channel | None:
    """The channel already recorded for this funding outpoint (uq_channels_funding_tx_id_output_index), if any."""
    return (
        await session.execute(
            select(Channel).where(Channel.funding_tx_id == funding_txid, Channel.output_index == output_index)
        )
    ).scalar_one_or_none()


CHANNEL_OPEN_IDEMPOTENCY_TTL_SECONDS: Final = 86_400
CHANNEL_OPEN_LOCK_TTL_SECONDS: Final = 60
CHANNEL_OPEN_WAIT_SECONDS: Final = 3.0


def _channel_open_lock_key(idempotency_key: str) -> str:
    return f"kasgate:idempotency:channel_open:lock:{idempotency_key}"


def _channel_open_result_key(idempotency_key: str) -> str:
    return f"kasgate:idempotency:channel_open:result:{idempotency_key}"


def _channel_open_request_hash(body: ChannelOpenRequest) -> str:
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _channel_voucher_network() -> ChannelNetwork:
    return ChannelNetwork.MAINNET if get_settings().kaspa_network == "kaspa:mainnet" else ChannelNetwork.TESTNET_10


def _cached_channel_open_response(raw: str | bytes, request_hash: str) -> JSONResponse | None:
    try:
        cached = json.loads(raw)
        stored_hash = cached["request_hash"]
        status_code = int(cached["status_code"])
        content = cached["body"]
    except (ValueError, KeyError, TypeError):
        return None
    if stored_hash != request_hash:
        return JSONResponse(
            status_code=409,
            content={
                "error": "idempotency_conflict",
                "message": "idempotency_key was already used with a different channel open payload",
            },
        )
    return JSONResponse(status_code=status_code, content=content, headers={"X-KasGate-Idempotent-Replay": "true"})


async def _cache_channel_open_response(
    redis: Redis, idempotency_key: str, request_hash: str, status_code: int, content: dict[str, object]
) -> None:
    record = json.dumps({"request_hash": request_hash, "status_code": status_code, "body": content}, sort_keys=True)
    try:
        await redis.set(_channel_open_result_key(idempotency_key), record, ex=CHANNEL_OPEN_IDEMPOTENCY_TTL_SECONDS)
    except RedisError:
        logger.warning("could not cache channel open idempotency result for %s", idempotency_key)


@router.post("/channels", status_code=201, dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))])
async def open_channel(
    request: Request,
    body: ChannelOpenRequest,
    session: DbSession,
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    """Record a channel ONLY from a VerifiedOpen (exact script, amount and >= 1 confirmation).

    kasgate-private-402-v1: for a Private 402 endpoint `merchant_pubkey` must be a key GET /v1/channels/params handed
    out for this slug; the channel row stores its HD index (`private_hd_index`, unique per slug).

    kasgate-channel-open-v1 (channel red-team findings 1 and 2): `buyer_sig` must verify over the request as sent
    (merchant_pubkey included, empty when absent) before any derived key is resolved, any chain lookup is made or
    anything is recorded, so only the buyer can bind its funded channel to a slug. An `expected_price_sompi` that
    differs from the price the channel would be snapshotted at is refused before recording. The 201 and the
    409 `channel_exists` both report the recorded slug and snapshot price.
    """
    if body.idempotency_key is None:
        return await _open_channel_inner(request, body, session, engine, redis)

    req_hash = _channel_open_request_hash(body)
    res_key = _channel_open_result_key(body.idempotency_key)
    idem_lock_key = _channel_open_lock_key(body.idempotency_key)
    try:
        cached_raw = await redis.get(res_key)
    except RedisError:
        logger.exception("channel open idempotency store unavailable")
        return _unavailable("service_unavailable", "channel registration is temporarily unavailable")
    if cached_raw is not None:
        cached_resp = _cached_channel_open_response(cached_raw, req_hash)
        if cached_resp is not None:
            return cached_resp

    try:
        lock_acquired = bool(await redis.set(idem_lock_key, "1", nx=True, ex=CHANNEL_OPEN_LOCK_TTL_SECONDS))
    except RedisError:
        logger.exception("channel open idempotency lock unavailable")
        return _unavailable("service_unavailable", "channel registration is temporarily unavailable")

    if not lock_acquired:
        deadline = time.monotonic() + CHANNEL_OPEN_WAIT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            try:
                cached_raw = await redis.get(res_key)
            except RedisError:
                return _unavailable("service_unavailable", "channel registration is temporarily unavailable")
            if cached_raw is not None:
                cached_resp = _cached_channel_open_response(cached_raw, req_hash)
                if cached_resp is not None:
                    return cached_resp
        return JSONResponse(
            status_code=409,
            content={
                "error": "idempotency_in_progress",
                "message": "a channel open request with this idempotency_key is already in progress",
            },
        )

    try:
        try:
            cached_raw = await redis.get(res_key)
        except RedisError:
            return _unavailable("service_unavailable", "channel registration is temporarily unavailable")
        if cached_raw is not None:
            cached_resp = _cached_channel_open_response(cached_raw, req_hash)
            if cached_resp is not None:
                return cached_resp
        response = await _open_channel_inner(request, body, session, engine, redis)
        if response.status_code == 201:
            try:
                content = json.loads(bytes(response.body).decode("utf-8"))
                if isinstance(content, dict):
                    await _cache_channel_open_response(redis, body.idempotency_key, req_hash, 201, content)
            except (ValueError, UnicodeDecodeError):
                pass
        return response
    finally:
        try:
            await redis.delete(idem_lock_key)
        except RedisError:
            logger.warning("could not release channel open idempotency lock for %s", body.idempotency_key)


async def _open_channel_inner(
    request: Request,
    body: ChannelOpenRequest,
    session: AsyncSession,
    engine: PaymentVerifier,
    redis: Redis,
) -> JSONResponse:
    found = await _listed_endpoint(session, body.slug)
    if found is None:
        return _not_found()
    endpoint, payout_address = found
    if not channels_accepted_on(endpoint):
        return _disabled(endpoint)
    if not await asyncio.to_thread(open_signature_valid, body):
        return _signature_invalid()
    if channel_capacity_over_beta_cap(body.capacity_sompi):
        return JSONResponse(
            status_code=400,
            content={
                "error": "channel_capacity_exceeds_beta_cap",
                "message": (
                    f"capacity_sompi {body.capacity_sompi} exceeds the beta channel capacity cap of "
                    f"{channel_beta_capacity_cap_sompi()} sompi; nothing was recorded"
                ),
            },
        )
    existing = await _recorded_channel(session, body.funding_txid, body.output_index)
    if existing is not None:
        return _channel_exists(existing, body.buyer_pubkey)
    private_index: int | None = None
    merchant_pubkey: str | None = None
    if endpoint.private_402_enabled:
        if body.merchant_pubkey is None:
            return _private_channel_error("send the merchant_pubkey of the channel params used for this channel")
        try:
            derived = await load_channel_binding(redis, endpoint.slug, body.merchant_pubkey)
        except RedisError:
            logger.exception("channel params binding store unavailable")
            return _unavailable("service_unavailable", "channel registration is temporarily unavailable")
        if derived is None or not merchant_key_matches(endpoint, derived):
            return _private_channel_error("merchant_pubkey was not issued for this endpoint by GET /v1/channels/params")
        private_index, merchant_pubkey = derived.index, derived.xonly_pubkey
    try:
        params = channel_params(endpoint, payout_address, get_settings(), merchant_pubkey=merchant_pubkey)
    except ChannelError as exc:
        return _channel_error(exc)
    if body.merchant_pubkey is not None and body.merchant_pubkey != params.merchant_pubkey:
        return JSONResponse(
            status_code=422,
            content={"error": "merchant_pubkey_mismatch", "message": "merchant_pubkey is not this endpoint's key"},
        )
    if body.expected_price_sompi is not None and body.expected_price_sompi != params.price_sompi:
        return JSONResponse(
            status_code=422,
            content={
                "error": "price_mismatch",
                "message": (
                    f"expected_price_sompi {body.expected_price_sompi} is not the channel price {params.price_sompi} "
                    "this channel would be recorded at; nothing was recorded"
                ),
            },
        )
    if body.first_voucher is not None and body.first_voucher.sequence != 1:
        return JSONResponse(
            status_code=422,
            content={
                "error": CHANNEL_REJECTED,
                "reason": "bad_sequence",
                "message": "first_voucher.sequence must be 1 for one-step channel open; nothing was recorded",
            },
        )
    try:
        verified = await verify_open(cast(ChannelNode, engine), get_channel_lookup(request), params, body)
    except ChannelError as exc:
        return _channel_error(exc)

    accepted_first = None
    if body.first_voucher is not None:
        initial_snapshot = ChannelSnapshot(
            covenant_id=verified.covenant_id,
            buyer_pubkey=body.buyer_pubkey,
            capacity_sompi=verified.capacity_sompi,
            open_daa=verified.open_daa,
            timeout_daa=params.timeout_daa,
            last_sequence=0,
            last_settled_sompi=0,
            status="open",
            # The close fee rate of the covenant this channel was actually funded on (100 or legacy 150 bps), the
            # same rule recorded channels use; never assume the current default.
            close_fee_bps=recorded_channel_close_fee_bps(
                get_settings(),
                script_public_key=getattr(verified, "script_public_key", ""),
                buyer_pubkey=body.buyer_pubkey,
                merchant_pubkey=getattr(verified, "merchant_pubkey", params.merchant_pubkey),
                timeout_daa=params.timeout_daa,
            ),
        )
        try:
            node_daa = await cast(ChannelNode, engine).virtual_daa_score()
        except Exception:
            logger.warning("could not fetch virtual DAA score for one-step channel open; failing closed")
            return JSONResponse(
                status_code=503,
                content={
                    "error": "rpc_unavailable",
                    "message": "unable to fetch current DAA score from Kaspa node",
                },
            )
        current_daa = max(verified.open_daa, node_daa)
        try:
            accepted_first = await asyncio.to_thread(
                check_voucher,
                initial_snapshot,
                body.first_voucher,
                params.price_sompi,
                current_daa,
                _channel_voucher_network(),
            )
        except VoucherRejected as exc:
            return JSONResponse(
                status_code=422,
                content={"error": CHANNEL_REJECTED, "reason": exc.code, "message": exc.detail},
            )

    channel = Channel(
        covenant_id=verified.covenant_id,
        slug=endpoint.slug,
        merchant_id=endpoint.merchant_id,
        buyer_pubkey=body.buyer_pubkey,
        capacity_sompi=verified.capacity_sompi,
        funding_tx_id=body.funding_txid,
        output_index=body.output_index,
        open_daa=verified.open_daa,
        timeout_daa=params.timeout_daa,
        last_sequence=0 if accepted_first is None else accepted_first.sequence,
        last_settled_sompi=0 if accepted_first is None else accepted_first.settled_sompi,
        last_voucher_sig=None if accepted_first is None else accepted_first.sig,
        script_public_key=getattr(verified, "script_public_key", ""),
        merchant_pubkey=getattr(verified, "merchant_pubkey", params.merchant_pubkey),
        price_sompi=params.price_sompi,
        status=ChannelStatus.OPEN,
        private_hd_index=private_index,
    )
    session.add(channel)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        recorded = await _recorded_channel(session, body.funding_txid, body.output_index)
        if recorded is None:
            recorded = (
                await session.execute(select(Channel).where(Channel.covenant_id == verified.covenant_id))
            ).scalar_one_or_none()
        if recorded is None:
            # Another unique index fired (e.g. a private HD index); no recorded channel to report.
            return JSONResponse(
                status_code=409, content={"error": "channel_exists", "message": "this channel is already recorded"}
            )
        return _channel_exists(recorded, body.buyer_pubkey)
    await enqueue_event(
        session,
        merchant_id=channel.merchant_id,
        event_type="channel.opened",
        data={
            "channel_id": channel.covenant_id,
            "slug": channel.slug,
            "capacity_sompi": channel.capacity_sompi,
            "open_daa": channel.open_daa,
        },
        source_id=channel.covenant_id,
    )
    await session.commit()
    if merchant_pubkey is not None:
        try:
            await drop_channel_binding(redis, endpoint.slug, merchant_pubkey)
        except RedisError:
            logger.warning("could not drop the channel params binding; the unique channel index still blocks reuse")
    response_content: dict[str, object] = {
        "channel_id": channel.covenant_id,
        "slug": channel.slug,
        "price_sompi": channel.price_sompi,
    }
    if accepted_first is not None:
        response_content["first_voucher"] = {
            "sequence": accepted_first.sequence,
            "settled_sompi": accepted_first.settled_sompi,
            "fee_at_close_sompi": accepted_first.fee_at_close_sompi,
            "closable": accepted_first.closable,
        }
    return JSONResponse(status_code=201, content=response_content)


def _private_channel_error(message: str) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": "private_channel_key_unknown", "message": message})


# ---------------------------------------------------------------- merchant API


class ChannelVoucherRead(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    covenant_id: Hex64
    sequence: Sompi
    settled_sompi: Sompi
    sig: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{128}$")]


class ChannelRead(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    channel_id: Hex64
    covenant_id: Hex64
    slug: StrictStr
    status: Literal["open", "closed", "refunded"]
    buyer_pubkey: Hex64
    merchant_pubkey: Hex64
    script_public_key: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]+$")]
    capacity_sompi: Sompi
    price_sompi: Sompi
    close_fee_bps: Sompi = CLOSE_FEE_BPS
    """On-chain close fee rate of this channel's covenant (floor 0.2 KAS): 100 bps (1.0 %) for channels opened on the
    current covenant, 150 bps (1.5 %) for channels opened earlier on the 1.5 % covenant, which keep that rate."""
    funding_tx_id: Hex64
    output_index: Sompi
    last_sequence: Sompi
    last_settled_sompi: Sompi
    close_fee_sompi: Sompi
    closable: bool
    min_closable_settled_sompi: Sompi
    open_daa: Sompi
    timeout_daa: Sompi
    close_by_daa: StrictInt
    refund_after_daa: Sompi
    close_by_approx_at: datetime | None
    close_tx_id: Hex64 | None
    created_at: datetime
    updated_at: datetime


class ChannelLatestRead(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    channel: ChannelRead
    voucher: ChannelVoucherRead | None


def channel_read(channel: Channel, deadline: CloseBy | None) -> ChannelRead:
    open_ = channel.status is ChannelStatus.OPEN
    fee_bps = channel_close_fee_bps(channel)
    return ChannelRead(
        channel_id=channel.covenant_id,
        covenant_id=channel.covenant_id,
        slug=channel.slug,
        status=channel.status.value,
        buyer_pubkey=channel.buyer_pubkey,
        merchant_pubkey=channel.merchant_pubkey,
        script_public_key=channel.script_public_key,
        capacity_sompi=channel.capacity_sompi,
        price_sompi=channel.price_sompi,
        close_fee_bps=fee_bps,
        funding_tx_id=channel.funding_tx_id,
        output_index=channel.output_index,
        last_sequence=channel.last_sequence,
        last_settled_sompi=channel.last_settled_sompi,
        close_fee_sompi=close_fee(channel.last_settled_sompi, fee_bps),
        closable=vault_closable(channel.last_settled_sompi, fee_bps),
        min_closable_settled_sompi=min_closable_settled_sompi(fee_bps),
        open_daa=channel.open_daa,
        timeout_daa=channel.timeout_daa,
        close_by_daa=channel.open_daa + channel.timeout_daa - SAFETY_MARGIN_DAA,
        refund_after_daa=channel.open_daa + channel.timeout_daa,
        close_by_approx_at=deadline.approx_close_by if open_ and deadline is not None else None,
        close_tx_id=None if open_ else channel.close_tx_id,
        created_at=channel.created_at,
        updated_at=channel.updated_at,
    )


async def _current_daa(engine: PaymentVerifier) -> int | None:
    try:
        return await engine.virtual_daa_score()
    except PaymentVerificationError as exc:
        logger.warning("channel close-by: virtual DAA unavailable: %s", exc.message)
        return None


async def _reads(engine: PaymentVerifier, channels: list[Channel]) -> list[ChannelRead]:
    daa = None
    if any(c.status is ChannelStatus.OPEN for c in channels):
        daa = await _current_daa(engine)
    return [
        channel_read(
            channel,
            close_by(channel.open_daa, channel.timeout_daa, daa)
            if daa is not None and channel.status is ChannelStatus.OPEN
            else None,
        )
        for channel in channels
    ]


merchant_router = APIRouter(prefix="/v1/merchant", tags=["channels"])


@merchant_router.get("/channels", response_model=list[ChannelRead])
async def list_channels(
    merchant: CurrentMerchant,
    session: DbSession,
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ChannelRead]:
    rows = list(
        (
            await session.execute(
                select(Channel)
                .where(Channel.merchant_id == merchant.id)
                .order_by(desc(Channel.created_at), desc(Channel.id))
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
    )
    return await _reads(engine, rows)


@merchant_router.get("/channels/{channel_id}", response_model=ChannelRead)
async def read_channel(
    merchant: CurrentMerchant,
    session: DbSession,
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    channel_id: Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")],
) -> ChannelRead | JSONResponse:
    channel = (
        await session.execute(
            select(Channel).where(Channel.covenant_id == channel_id, Channel.merchant_id == merchant.id)
        )
    ).scalar_one_or_none()
    if channel is None:
        return JSONResponse(status_code=404, content={"error": "channel_not_found", "message": "no such channel"})
    (read,) = await _reads(engine, [channel])
    return read


@merchant_router.get("/channels/{channel_id}/latest", response_model=ChannelLatestRead)
async def latest_voucher(
    merchant: CurrentMerchant,
    session: DbSession,
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    channel_id: Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")],
) -> ChannelLatestRead | JSONResponse:
    channel = (
        await session.execute(
            select(Channel).where(Channel.covenant_id == channel_id, Channel.merchant_id == merchant.id)
        )
    ).scalar_one_or_none()
    if channel is None:
        return JSONResponse(status_code=404, content={"error": "channel_not_found", "message": "no such channel"})
    (read,) = await _reads(engine, [channel])
    voucher = None
    if channel.last_sequence > 0 and channel.last_voucher_sig is not None:
        voucher = ChannelVoucherRead(
            covenant_id=channel.covenant_id,
            sequence=channel.last_sequence,
            settled_sompi=channel.last_settled_sompi,
            sig=channel.last_voucher_sig,
        )
    return ChannelLatestRead(channel=read, voucher=voucher)


# ---------------------------------------------------------------- 02's watcher seams: ChannelStore and ChannelEventHook


class SqlChannelStore:
    """`app.channels.ChannelStore` over the `channels` table."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self._maker = maker

    async def list_open_channels(self) -> Sequence[OpenChannelRef]:
        async with self._maker() as session:
            rows = (await session.execute(select(Channel).where(Channel.status == ChannelStatus.OPEN))).scalars()
            return [
                OpenChannelRef(
                    covenant_id=row.covenant_id,
                    funding_tx_id=row.funding_tx_id,
                    output_index=row.output_index,
                    script_public_key=row.script_public_key,
                    last_settled_sompi=row.last_settled_sompi,
                )
                for row in rows
            ]

    async def mark_channel_spent(
        self, covenant_id: str, status: Literal["closed", "refunded"], close_tx_id: str
    ) -> bool:
        """Move an OPEN channel to closed/refunded with its spend txid; False when unknown or no longer open.

        On a real transition, `channel.closed` / `channel.refunded` is enqueued in the same commit as the status
        change (same payload 02's watcher would pass to the hook), so a crash before the hook cannot lose the event.
        """
        async with self._maker() as session:
            channel = (
                await session.execute(select(Channel).where(Channel.covenant_id == covenant_id).with_for_update())
            ).scalar_one_or_none()
            if channel is None or channel.status is not ChannelStatus.OPEN:
                return False
            channel.status = ChannelStatus(status)
            channel.close_tx_id = close_tx_id
            await session.flush()
            data: dict[str, object] = {"channel_id": channel.covenant_id, "close_tx_id": close_tx_id}
            if status == "closed":
                data["last_settled_sompi"] = channel.last_settled_sompi
            await enqueue_event(
                session,
                merchant_id=channel.merchant_id,
                event_type=f"channel.{status}",
                data=data,
                source_id=channel.covenant_id,
            )
            await session.commit()
            return True


def webhook_hook(maker: async_sessionmaker[AsyncSession]) -> Callable[[str, Mapping[str, Any]], Awaitable[None]]:
    """02's ChannelEventHook. close/refund events are already written by `mark_channel_spent`; those are ignored."""

    async def hook(event_type: str, data: Mapping[str, Any]) -> None:
        if event_type in {"channel.closed", "channel.refunded"}:
            return
        covenant_id = str(data["channel_id"])
        async with maker() as session:
            merchant_id = (
                await session.execute(select(Channel.merchant_id).where(Channel.covenant_id == covenant_id))
            ).scalar_one_or_none()
            if merchant_id is None:
                return
            await enqueue_event(
                session, merchant_id=merchant_id, event_type=event_type, data=data, source_id=covenant_id
            )
            await session.commit()

    return hook
