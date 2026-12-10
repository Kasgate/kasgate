"""`GET /v1/channels/params` body and the startup guard (testnet-10 only)."""

from typing import Annotated, Final, Literal, Protocol

from kaspa import Address, pay_to_address_script
from pydantic import BaseModel, ConfigDict, Field

from app.channels.covenant import (
    ADDRESS_PREFIX,
    COMPILER_VERSION,
    MAX_MINER_FEE_SOMPI,
    MIN_CAPACITY_SOMPI,
    NETWORK_ID,
    SOURCE_SHA256,
    TIMEOUT_DAA,
)
from app.channels.errors import ChannelError
from app.channels.voucher import VOUCHER_TAG

Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_P2PK_SCRIPT_HEX_LEN: Final = 68


class ChannelsEndpoint(Protocol):
    """What the params route needs from an endpoint row (03 passes `Endpoint` + its merchant's payout address)."""

    @property
    def slug(self) -> str: ...

    @property
    def price_sompi(self) -> int | None: ...

    @property
    def channel_price_sompi(self) -> int | None: ...


class ChannelsSettings(Protocol):
    @property
    def kaspa_network(self) -> str: ...

    @property
    def kasgate_treasury_address(self) -> str: ...

    @property
    def channels_enabled(self) -> bool: ...


class ChannelParamsOut(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    network: Literal["testnet-10"] = "testnet-10"
    merchant_pubkey: Hex32
    treasury_address: str
    timeout_daa: int = TIMEOUT_DAA
    min_capacity_sompi: int = MIN_CAPACITY_SOMPI
    max_miner_fee_sompi: int = MAX_MINER_FEE_SOMPI
    price_sompi: Annotated[int, Field(gt=0)]
    source_sha256: Hex32 = SOURCE_SHA256
    compiler_version: str = COMPILER_VERSION
    voucher_tag: Literal["KasGate-Channel-Voucher-v1"] = VOUCHER_TAG


def _parse_address(address: str) -> Address:
    if not address.startswith(f"{ADDRESS_PREFIX}:") or not Address.validate(address):
        raise ChannelError("payout_not_p2pk_schnorr", 422, "payout address is not a valid kaspatest: address")
    return Address(address)


def merchant_xonly_pubkey(payout_address: str) -> bytes:
    """32-byte x-only Schnorr key of a `kaspatest:` P2PK address; 422 `payout_not_p2pk_schnorr` otherwise."""
    parsed = _parse_address(payout_address)
    if str(parsed.version) != "PubKey":
        raise ChannelError("payout_not_p2pk_schnorr", 422, "payout address must be a P2PK Schnorr address")
    script = str(pay_to_address_script(parsed).script)
    if len(script) != _P2PK_SCRIPT_HEX_LEN or not script.startswith("20") or not script.endswith("ac"):
        raise ChannelError("payout_not_p2pk_schnorr", 422, "payout address must be a P2PK Schnorr address")
    return bytes.fromhex(script[2:-2])


def assert_channels_allowed(settings: ChannelsSettings) -> None:
    """Refuse to start with channels on anything but testnet-10 or with a non-testnet treasury."""
    if not settings.channels_enabled:
        return
    if settings.kaspa_network != NETWORK_ID:
        raise RuntimeError("CHANNELS_ENABLED is testnet-10 only")
    if not settings.kasgate_treasury_address.startswith(f"{ADDRESS_PREFIX}:") or not Address.validate(
        settings.kasgate_treasury_address
    ):
        raise RuntimeError("CHANNELS_ENABLED requires a valid kaspatest: KASGATE_TREASURY_ADDRESS")


def channel_increment_sompi(endpoint: ChannelsEndpoint) -> int | None:
    """Effective voucher increment: `channel_price_sompi` if set, else `price_sompi`."""
    if endpoint.channel_price_sompi is not None:
        return endpoint.channel_price_sompi
    return endpoint.price_sompi


def channel_params(
    endpoint: ChannelsEndpoint,
    payout_address: str,
    settings: ChannelsSettings,
    *,
    merchant_pubkey: str | None = None,
) -> ChannelParamsOut:
    """Params a buyer SDK needs to compile the exact channel script for this endpoint.

    `merchant_pubkey` (kasgate-private-402-v1) overrides the static key of `payout_address` with a per-channel derived
    x-only key; it must be the x-only key of a kaspatest: P2PK address the caller derived.
    """
    if not settings.channels_enabled or settings.kaspa_network != NETWORK_ID:
        raise ChannelError("channels_disabled", 404, "channels are not enabled on this gateway")
    price = channel_increment_sompi(endpoint)
    if price is None or price <= 0:
        raise ChannelError("unsupported_price", 422, "channels need a fixed KAS price per call")
    return ChannelParamsOut(
        merchant_pubkey=merchant_pubkey if merchant_pubkey is not None else merchant_xonly_pubkey(payout_address).hex(),
        treasury_address=settings.kasgate_treasury_address,
        price_sompi=price,
    )
