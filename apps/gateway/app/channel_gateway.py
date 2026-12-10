"""kasgate-channels-v1 gateway half (testnet-10 only): routes, merchant API, 402 entry and 02's store/hook seams.

The gateway holds no keys, never signs and never submits a channel transaction. Params, open verification, voucher
decoding and checks, close-by math and the spend watcher come from 02's `app.channels`; this module wires them to the
`channels` table, `app.webhooks` and the HTTP API. The voucher payment path itself lives in `app.proxy`.
"""

import logging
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

from app.channels import (
    ChainLookup,
    ChannelError,
    ChannelNode,
    ChannelOpenIn,
    ChannelSnapshot,
    CloseBy,
    OpenChannelRef,
    channel_increment_sompi,
    channel_params,
    closable,
    close_by,
    close_fee,
    verify_open,
)
from app.config import get_settings
from app.deps import PaymentVerifier, get_db_session, get_engine, get_redis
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
from app.schemas import ChannelOffer
from app.security import RATE_LIMIT_UNPAID_PROXY, get_current_merchant, limit_by_ip
from app.webhooks import enqueue_event

logger = logging.getLogger(__name__)

SAFETY_MARGIN_DAA: Final = 36_000
CHANNEL_REJECTED: Final = "channel_payment_rejected"

Hex64 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Sompi = Annotated[StrictInt, Field(ge=0)]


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


def min_closable_settled_sompi() -> int:
    """Smallest settled_sompi for which `closable` is true, derived from `close_fee` (not a literal 0.4 KAS)."""
    fee_floor = close_fee(0)
    lo, hi = fee_floor, fee_floor * 4
    while not closable(hi):
        hi *= 2
    while lo < hi:
        mid = (lo + hi) // 2
        if closable(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


def snapshot_of(channel: Channel) -> ChannelSnapshot:
    """02's ChannelSnapshot from the (locked) row."""
    return ChannelSnapshot(
        covenant_id=channel.covenant_id,
        buyer_pubkey=channel.buyer_pubkey,
        capacity_sompi=channel.capacity_sompi,
        open_daa=channel.open_daa,
        timeout_daa=channel.timeout_daa,
        last_sequence=channel.last_sequence,
        last_settled_sompi=channel.last_settled_sompi,
        status=channel.status.value,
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
            .where(Endpoint.slug == slug, Endpoint.is_active.is_(True), Merchant.is_active.is_(True))
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1])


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
        return JSONResponse(content=params.model_dump(mode="json"))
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
    return JSONResponse(content=params.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


def get_channel_lookup(request: Request) -> ChainLookup:
    return cast(ChainLookup, request.app.state.channel_lookup)


@router.post("/channels", status_code=201, dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))])
async def open_channel(
    request: Request,
    body: ChannelOpenIn,
    session: DbSession,
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    """Record a channel ONLY from 02's VerifiedOpen (exact script, amount and >= 1 confirmation).

    kasgate-private-402-v1: for a Private 402 endpoint `merchant_pubkey` must be a key GET /v1/channels/params handed
    out for this slug; the channel row stores its HD index (`private_hd_index`, unique per slug).
    """
    found = await _listed_endpoint(session, body.slug)
    if found is None:
        return _not_found()
    endpoint, payout_address = found
    if not channels_accepted_on(endpoint):
        return _disabled(endpoint)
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
    try:
        verified = await verify_open(cast(ChannelNode, engine), get_channel_lookup(request), params, body)
    except ChannelError as exc:
        return _channel_error(exc)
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
        script_public_key=verified.script_public_key,
        merchant_pubkey=verified.merchant_pubkey,
        price_sompi=params.price_sompi,
        status=ChannelStatus.OPEN,
        private_hd_index=private_index,
    )
    session.add(channel)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        return JSONResponse(
            status_code=409, content={"error": "channel_exists", "message": "this channel is already recorded"}
        )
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
    return JSONResponse(status_code=201, content={"channel_id": channel.covenant_id})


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
        funding_tx_id=channel.funding_tx_id,
        output_index=channel.output_index,
        last_sequence=channel.last_sequence,
        last_settled_sompi=channel.last_settled_sompi,
        close_fee_sompi=close_fee(channel.last_settled_sompi),
        closable=closable(channel.last_settled_sompi),
        min_closable_settled_sompi=min_closable_settled_sompi(),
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
