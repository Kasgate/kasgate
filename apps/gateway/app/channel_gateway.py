"""kasgate-channels-v1 gateway half (testnet-10 only): rules, 02 seam, routes, merchant API and the watcher hook.

The gateway holds no keys, never signs and never submits a channel transaction. 02's package `app.channels` provides
params, open verification, voucher decoding/signature checks, `close_by` and the watcher; this module talks to it only
through `ChannelsBackend`. Until that package is importable every channel route answers 503 `channels_unavailable`
and no 402 advertises the scheme.
"""

import asyncio
import importlib
import logging
from datetime import datetime
from types import ModuleType
from typing import Annotated, Any, Final, Literal, Protocol, cast
from urllib.parse import quote

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.deps import PaymentVerifier, get_db_session, get_engine
from app.models import Channel, ChannelStatus, Endpoint, Merchant, PriceCurrency
from app.payments import PaymentVerificationError
from app.schemas import ChannelOffer
from app.security import RATE_LIMIT_UNPAID_PROXY, get_current_merchant, limit_by_ip
from app.webhooks import enqueue_event

logger = logging.getLogger(__name__)

MIN_OUTPUT_SOMPI: Final = 20_000_000
FEE_FLOOR_SOMPI: Final = 20_000_000
MAX_MINER_FEE_SOMPI: Final = 2_000_000
SAFETY_MARGIN_DAA: Final = 36_000
MIN_CAPACITY_SOMPI: Final = 500_000_000
MAX_VOUCHER_HEADER_BYTES: Final = 1024
WATCHER_INTERVAL_SECONDS: Final = 60.0
CHANNEL_REJECTED: Final = "channel_payment_rejected"

Hex64 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Sompi = Annotated[StrictInt, Field(ge=0)]


def close_fee(settled_sompi: int) -> int:
    """Treasury fee for a close: max(ceil(settled * 15 / 1000), 0.2 KAS), exact integer sompi."""
    return max(-(-settled_sompi * 15 // 1000), FEE_FLOOR_SOMPI)


def is_closable(settled_sompi: int) -> bool:
    """The contract only allows a close when output 0 (settled - fee) is at least 0.2 KAS."""
    return settled_sompi - close_fee(settled_sompi) >= MIN_OUTPUT_SOMPI


def voucher_cutoff_daa(open_daa: int, timeout_daa: int) -> int:
    """Vouchers are accepted only while current DAA < this (about 1 h before the buyer's refund path opens)."""
    return open_daa + timeout_daa - SAFETY_MARGIN_DAA


# ---------------------------------------------------------------- 02 seam


class ChannelSnapshot(BaseModel):
    """The locked channel row as handed to 02's pure `check_voucher`."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    covenant_id: Hex64
    buyer_pubkey: Hex64
    capacity_sompi: Sompi
    open_daa: Sompi
    timeout_daa: Sompi
    last_sequence: Sompi
    last_settled_sompi: Sompi
    status: Literal["open", "closed", "refunded"]


class ChannelOpenIn(BaseModel):
    """`POST /v1/channels` body (field-for-field 02's `ChannelOpenIn`)."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    slug: Annotated[StrictStr, Field(min_length=1, max_length=64)]
    funding_txid: Hex64
    output_index: Annotated[StrictInt, Field(ge=0, le=2**31 - 1)]
    buyer_pubkey: Hex64
    capacity_sompi: Annotated[StrictInt, Field(ge=MIN_CAPACITY_SOMPI, le=2**63 - 1)]


class VoucherLike(Protocol):
    @property
    def covenant_id(self) -> str: ...
    @property
    def sequence(self) -> int: ...
    @property
    def settled_sompi(self) -> int: ...
    @property
    def sig(self) -> str: ...


class VerifiedOpenLike(Protocol):
    @property
    def covenant_id(self) -> str: ...
    @property
    def open_daa(self) -> int: ...
    @property
    def capacity_sompi(self) -> int: ...
    @property
    def script_public_key(self) -> str: ...
    @property
    def merchant_pubkey(self) -> str: ...


class CloseByLike(Protocol):
    @property
    def close_by_daa(self) -> int: ...
    @property
    def refund_after_daa(self) -> int: ...
    @property
    def approx_close_by(self) -> datetime: ...


class ChannelsBackend(Protocol):
    """What 03 calls in 02's `app.channels` (see CONTRACTS kasgate-channels-v1)."""

    channel_error: type[Exception]  # 02's ChannelError: `.code` str, `.http` int
    voucher_rejected: type[Exception]  # 02's VoucherRejected: `.code` str

    def channel_params(self, endpoint: Endpoint, settings: Settings) -> BaseModel: ...

    async def verify_open(
        self, engine: PaymentVerifier, params: BaseModel, body: ChannelOpenIn
    ) -> VerifiedOpenLike: ...

    def decode_voucher_header(self, value: str) -> VoucherLike: ...

    def check_voucher(
        self, channel: ChannelSnapshot, voucher: VoucherLike, price_sompi: int, current_daa: int
    ) -> object: ...

    def close_by(self, open_daa: int, timeout_daa: int, current_daa: int) -> CloseByLike: ...

    async def run_channel_watcher(
        self, session_factory: async_sessionmaker[AsyncSession], engine: PaymentVerifier, interval: float
    ) -> None: ...

    def assert_channels_allowed(self, settings: Settings) -> None: ...


class _ModuleBackend:
    """Adapter from 02's module-level functions to `ChannelsBackend`."""

    def __init__(self, module: ModuleType) -> None:
        self._m = module
        self.channel_error: type[Exception] = module.ChannelError
        self.voucher_rejected: type[Exception] = module.VoucherRejected

    def channel_params(self, endpoint: Endpoint, settings: Settings) -> BaseModel:
        return cast(BaseModel, self._m.channel_params(endpoint, settings))

    async def verify_open(self, engine: PaymentVerifier, params: BaseModel, body: ChannelOpenIn) -> VerifiedOpenLike:
        native = self._m.ChannelOpenIn.model_validate(body.model_dump())
        return cast(VerifiedOpenLike, await self._m.verify_open(engine, params, native))

    def decode_voucher_header(self, value: str) -> VoucherLike:
        return cast(VoucherLike, self._m.decode_voucher_header(value))

    def check_voucher(
        self, channel: ChannelSnapshot, voucher: VoucherLike, price_sompi: int, current_daa: int
    ) -> object:
        native = self._m.ChannelSnapshot.model_validate(channel.model_dump())
        return cast(object, self._m.check_voucher(native, voucher, price_sompi, current_daa))

    def close_by(self, open_daa: int, timeout_daa: int, current_daa: int) -> CloseByLike:
        return cast(CloseByLike, self._m.close_by(open_daa, timeout_daa, current_daa))

    async def run_channel_watcher(
        self, session_factory: async_sessionmaker[AsyncSession], engine: PaymentVerifier, interval: float
    ) -> None:
        await self._m.run_channel_watcher(session_factory, engine, interval=interval)

    def assert_channels_allowed(self, settings: Settings) -> None:
        self._m.assert_channels_allowed(settings)


def load_channels_backend() -> ChannelsBackend | None:
    """02's `app.channels`, or None while it is not part of this build."""
    try:
        module = importlib.import_module("app.channels")
    except ModuleNotFoundError as exc:
        if exc.name not in {"app.channels"}:
            raise
        logger.error("CHANNELS_ENABLED is set but app.channels is not installed; channels stay unavailable")
        return None
    return _ModuleBackend(module)


def channels_backend(request: Request) -> ChannelsBackend | None:
    """The backend when channels are enabled on this (testnet-10) gateway, else None."""
    if not get_settings().channels_enabled:
        return None
    return cast(ChannelsBackend | None, getattr(request.app.state, "channels_backend", None))


def start_channel_watcher(
    backend: ChannelsBackend, maker: async_sessionmaker[AsyncSession], engine: PaymentVerifier
) -> "asyncio.Task[None]":
    return asyncio.create_task(backend.run_channel_watcher(maker, engine, WATCHER_INTERVAL_SECONDS))


# ---------------------------------------------------------------- payment rules and 402


class ChannelRuleError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def snapshot_of(channel: Channel) -> ChannelSnapshot:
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


def enforce_channel_rules(channel: ChannelSnapshot, voucher: VoucherLike, price_sompi: int, current_daa: int) -> None:
    """The spec's non-signature acceptance rules, in 02's order. Raises ChannelRuleError. Integer sompi only."""
    if channel.status != "open":
        raise ChannelRuleError("channel_not_open", "the channel is not open")
    if voucher.covenant_id != channel.covenant_id:
        raise ChannelRuleError("covenant_mismatch", "the voucher is for another channel")
    if voucher.sequence != channel.last_sequence + 1:
        raise ChannelRuleError("bad_sequence", f"sequence must be {channel.last_sequence + 1}")
    if voucher.settled_sompi != channel.last_settled_sompi + price_sompi:
        raise ChannelRuleError("bad_amount", f"settled_sompi must be {channel.last_settled_sompi + price_sompi}")
    settled = voucher.settled_sompi
    if settled + close_fee(settled) + MIN_OUTPUT_SOMPI + MAX_MINER_FEE_SOMPI > channel.capacity_sompi:
        raise ChannelRuleError("over_capacity", "the channel capacity does not cover this call; open a new channel")
    if current_daa >= voucher_cutoff_daa(channel.open_daa, channel.timeout_daa):
        raise ChannelRuleError("too_close_to_timeout", "the channel is too close to its refund timeout; close it")


def channel_offer_for(request: Request, endpoint: Endpoint) -> ChannelOffer | None:
    """The kasgate-channel-v1 `accepts` entry, when channels are live and this endpoint can be paid per call in KAS."""
    if channels_backend(request) is None:
        return None
    if (
        endpoint.price_currency is not PriceCurrency.KAS
        or endpoint.pricing_mode != "flat"
        or endpoint.prepaid_only
        or not endpoint.price_sompi
    ):
        return None
    return ChannelOffer(price_sompi=endpoint.price_sompi, params_url=f"/v1/channels/params?slug={quote(endpoint.slug)}")


def channel_rejection(reason: str, message: str, offer: ChannelOffer | None) -> JSONResponse:
    content: dict[str, object] = {"error": CHANNEL_REJECTED, "reason": reason, "message": message}
    if offer is not None:
        content["accepts"] = [offer.model_dump(mode="json")]
    return JSONResponse(status_code=402, content=content)


# ---------------------------------------------------------------- public routes: params and open

router = APIRouter(prefix="/v1", tags=["channels"])
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentMerchant = Annotated[Merchant, Depends(get_current_merchant)]


def _unavailable() -> JSONResponse:
    return JSONResponse(
        status_code=503, content={"error": "channels_unavailable", "message": "channels are not enabled"}
    )


def _channel_error(exc: Exception) -> JSONResponse:
    code = str(getattr(exc, "code", "channel_error"))
    status_code = int(getattr(exc, "http", 422))
    return JSONResponse(status_code=status_code, content={"error": code, "message": code.replace("_", " ")})


async def _listed_endpoint(session: AsyncSession, slug: str) -> Endpoint | None:
    return (
        await session.execute(
            select(Endpoint)
            .join(Merchant, Merchant.id == Endpoint.merchant_id)
            .options(selectinload(Endpoint.merchant))
            .where(Endpoint.slug == slug, Endpoint.is_active.is_(True), Merchant.is_active.is_(True))
        )
    ).scalar_one_or_none()


@router.get("/channels/params", dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))])
async def get_channel_params(
    request: Request, session: DbSession, slug: Annotated[str, Query(min_length=1, max_length=64)]
) -> JSONResponse:
    backend = channels_backend(request)
    if backend is None:
        return _unavailable()
    endpoint = await _listed_endpoint(session, slug)
    if endpoint is None:
        return JSONResponse(status_code=404, content={"error": "endpoint_not_found", "message": "no such endpoint"})
    try:
        params = backend.channel_params(endpoint, get_settings())
    except backend.channel_error as exc:
        return _channel_error(exc)
    return JSONResponse(content=params.model_dump(mode="json"))


@router.post("/channels", status_code=201, dependencies=[Depends(limit_by_ip(RATE_LIMIT_UNPAID_PROXY))])
async def open_channel(
    request: Request,
    body: ChannelOpenIn,
    session: DbSession,
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
) -> JSONResponse:
    """Record a channel ONLY from 02's VerifiedOpen (exact script, amount and >= 1 confirmation)."""
    backend = channels_backend(request)
    if backend is None:
        return _unavailable()
    endpoint = await _listed_endpoint(session, body.slug)
    if endpoint is None:
        return JSONResponse(status_code=404, content={"error": "endpoint_not_found", "message": "no such endpoint"})
    try:
        params = backend.channel_params(endpoint, get_settings())
        verified = await backend.verify_open(engine, params, body)
    except backend.channel_error as exc:
        return _channel_error(exc)
    terms = params.model_dump(mode="json")
    channel = Channel(
        covenant_id=verified.covenant_id,
        slug=endpoint.slug,
        merchant_id=endpoint.merchant_id,
        buyer_pubkey=body.buyer_pubkey,
        capacity_sompi=verified.capacity_sompi,
        funding_tx_id=body.funding_txid,
        output_index=body.output_index,
        open_daa=verified.open_daa,
        timeout_daa=int(terms["timeout_daa"]),
        script_public_key=verified.script_public_key,
        merchant_pubkey=verified.merchant_pubkey,
        price_sompi=int(terms["price_sompi"]),
        status=ChannelStatus.OPEN,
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
    return JSONResponse(status_code=201, content={"channel_id": channel.covenant_id})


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
    capacity_sompi: Sompi
    price_sompi: Sompi
    funding_tx_id: Hex64
    output_index: Sompi
    last_sequence: Sompi
    last_settled_sompi: Sompi
    close_fee_sompi: Sompi
    closable: bool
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


def channel_read(channel: Channel, close_by: CloseByLike | None) -> ChannelRead:
    open_ = channel.status is ChannelStatus.OPEN
    return ChannelRead(
        channel_id=channel.covenant_id,
        covenant_id=channel.covenant_id,
        slug=channel.slug,
        status=channel.status.value,
        buyer_pubkey=channel.buyer_pubkey,
        capacity_sompi=channel.capacity_sompi,
        price_sompi=channel.price_sompi,
        funding_tx_id=channel.funding_tx_id,
        output_index=channel.output_index,
        last_sequence=channel.last_sequence,
        last_settled_sompi=channel.last_settled_sompi,
        close_fee_sompi=close_fee(channel.last_settled_sompi),
        closable=is_closable(channel.last_settled_sompi),
        open_daa=channel.open_daa,
        timeout_daa=channel.timeout_daa,
        close_by_daa=voucher_cutoff_daa(channel.open_daa, channel.timeout_daa),
        refund_after_daa=channel.open_daa + channel.timeout_daa,
        close_by_approx_at=close_by.approx_close_by if open_ and close_by is not None else None,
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


async def _reads(request: Request, engine: PaymentVerifier, channels: list[Channel]) -> list[ChannelRead]:
    backend = channels_backend(request)
    daa = None
    if backend is not None and any(c.status is ChannelStatus.OPEN for c in channels):
        daa = await _current_daa(engine)
    out = []
    for channel in channels:
        close_by = None
        if backend is not None and daa is not None and channel.status is ChannelStatus.OPEN:
            close_by = backend.close_by(channel.open_daa, channel.timeout_daa, daa)
        out.append(channel_read(channel, close_by))
    return out


merchant_router = APIRouter(prefix="/v1/merchant", tags=["channels"])


@merchant_router.get("/channels", response_model=list[ChannelRead])
async def list_channels(
    request: Request,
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
    return await _reads(request, engine, rows)


@merchant_router.get("/channels/{channel_id}/latest", response_model=ChannelLatestRead)
async def latest_voucher(
    request: Request,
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
    (read,) = await _reads(request, engine, [channel])
    voucher = None
    if channel.last_sequence > 0 and channel.last_voucher_sig is not None:
        voucher = ChannelVoucherRead(
            covenant_id=channel.covenant_id,
            sequence=channel.last_sequence,
            settled_sompi=channel.last_settled_sompi,
            sig=channel.last_voucher_sig,
        )
    return ChannelLatestRead(channel=read, voucher=voucher)


# ---------------------------------------------------------------- watcher hook (called by 02's run_channel_watcher)


async def record_channel_spend(
    session: AsyncSession, covenant_id: str, *, status: Literal["closed", "refunded"], close_tx_id: str
) -> bool:
    """Move an OPEN channel to closed/refunded with its spend txid, emit the webhook event, commit.

    Returns False (no change, no event) when the channel is unknown or no longer open.
    """
    channel = (
        await session.execute(select(Channel).where(Channel.covenant_id == covenant_id).with_for_update())
    ).scalar_one_or_none()
    if channel is None or channel.status is not ChannelStatus.OPEN:
        await session.rollback()
        return False
    channel.status = ChannelStatus(status)
    channel.close_tx_id = close_tx_id
    await session.flush()
    data: dict[str, Any] = {"channel_id": channel.covenant_id, "close_tx_id": close_tx_id}
    if status == "closed":
        data["last_settled_sompi"] = channel.last_settled_sompi
    await enqueue_event(
        session, merchant_id=channel.merchant_id, event_type=f"channel.{status}", data=data, source_id=covenant_id
    )
    await session.commit()
    return True
