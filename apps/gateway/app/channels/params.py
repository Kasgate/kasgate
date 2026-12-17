"""`GET /v1/channels/params` body and the startup guard (testnet-10 only; mainnet gated off until cutover).

Wave 4A parameterizes the params / payout-key helpers by network, but a mainnet gateway only serves channels when the
explicit runtime opt-in is on (`app.covenants._common.mainnet_runtime_enabled`, default False) — and config.py still
refuses CHANNELS_ENABLED off testnet-10 until cutover, so this is defense in depth.
"""

import logging
from typing import Annotated, Final, Literal, Protocol

from kaspa import Address, pay_to_address_script
from pydantic import BaseModel, ConfigDict, Field

from app.channels.covenant import (
    ADDRESS_PREFIX_BY_NETWORK_BYTE,
    COMPILER_VERSION,
    MAINNET_NETWORK_BYTE,
    MAINNET_NETWORK_ID,
    MAX_MINER_FEE_SOMPI,
    MIN_CAPACITY_SOMPI,
    NETWORK_BYTE,
    NETWORK_BYTE_BY_ID,
    NETWORK_ID,
    SOURCE_SHA256,
    TIMEOUT_DAA,
    detect_channel_close_fee_bps,
    require_channel_network,
)
from app.channels.errors import ChannelError
from app.channels.voucher import CLOSE_FEE_BPS, VOUCHER_TAG
from app.covenants._common import mainnet_runtime_enabled

logger = logging.getLogger(__name__)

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

    network: Literal["testnet-10", "mainnet"] = "testnet-10"
    merchant_pubkey: Hex32
    treasury_address: str
    timeout_daa: int = TIMEOUT_DAA
    min_capacity_sompi: int = MIN_CAPACITY_SOMPI
    max_miner_fee_sompi: int = MAX_MINER_FEE_SOMPI
    price_sompi: Annotated[int, Field(gt=0)]
    source_sha256: Hex32 = SOURCE_SHA256
    compiler_version: str = COMPILER_VERSION
    voucher_tag: Literal["KasGate-Channel-Voucher-v1"] = VOUCHER_TAG


def _parse_address(address: str, network: int = NETWORK_BYTE) -> Address:
    prefix = ADDRESS_PREFIX_BY_NETWORK_BYTE[require_channel_network(network)]
    if not address.startswith(f"{prefix}:") or not Address.validate(address):
        raise ChannelError("payout_not_p2pk_schnorr", 422, f"payout address is not a valid {prefix}: address")
    return Address(address)


def merchant_xonly_pubkey(payout_address: str, network: int = NETWORK_BYTE) -> bytes:
    """32-byte x-only Schnorr key of a P2PK address on `network` (`kaspatest:` by default); 422 otherwise."""
    parsed = _parse_address(payout_address, network)
    if str(parsed.version) != "PubKey":
        raise ChannelError("payout_not_p2pk_schnorr", 422, "payout address must be a P2PK Schnorr address")
    script = str(pay_to_address_script(parsed).script)
    if len(script) != _P2PK_SCRIPT_HEX_LEN or not script.startswith("20") or not script.endswith("ac"):
        raise ChannelError("payout_not_p2pk_schnorr", 422, "payout address must be a P2PK Schnorr address")
    return bytes.fromhex(script[2:-2])


def channel_network_byte(settings: ChannelsSettings) -> int | None:
    """Network byte this gateway may serve channels on: 0x02 on testnet-10; 0x01 on mainnet ONLY with the explicit
    runtime opt-in (`mainnet_runtime_enabled`, default False); None otherwise (channels refused)."""
    if settings.kaspa_network == NETWORK_ID:
        return NETWORK_BYTE
    if settings.kaspa_network == MAINNET_NETWORK_ID and mainnet_runtime_enabled(settings):
        return MAINNET_NETWORK_BYTE
    return None


def assert_channels_allowed(settings: ChannelsSettings) -> None:
    """Refuse to start with channels on anything but testnet-10 (or an explicitly enabled mainnet) or with a
    treasury on another network."""
    if not settings.channels_enabled:
        return
    network = channel_network_byte(settings)
    if network is None:
        if settings.kaspa_network == MAINNET_NETWORK_ID:
            raise RuntimeError("CHANNELS_ENABLED is testnet-10 only (mainnet channels are disabled until cutover)")
        raise RuntimeError("CHANNELS_ENABLED is testnet-10 only")
    prefix = ADDRESS_PREFIX_BY_NETWORK_BYTE[network]
    if not settings.kasgate_treasury_address.startswith(f"{prefix}:") or not Address.validate(
        settings.kasgate_treasury_address
    ):
        raise RuntimeError(f"CHANNELS_ENABLED requires a valid {prefix}: KASGATE_TREASURY_ADDRESS")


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
    network = channel_network_byte(settings) if settings.channels_enabled else None
    if network is None:
        raise ChannelError("channels_disabled", 404, "channels are not enabled on this gateway")
    price = channel_increment_sompi(endpoint)
    if price is None or price <= 0:
        raise ChannelError("unsupported_price", 422, "channels need a fixed KAS price per call")
    static_key = (
        merchant_pubkey if merchant_pubkey is not None else merchant_xonly_pubkey(payout_address, network).hex()
    )
    return ChannelParamsOut(
        network="mainnet" if network == MAINNET_NETWORK_BYTE else "testnet-10",
        merchant_pubkey=static_key,
        treasury_address=settings.kasgate_treasury_address,
        price_sompi=price,
    )


def recorded_channel_close_fee_bps(
    settings: ChannelsSettings,
    *,
    script_public_key: str,
    buyer_pubkey: str,
    merchant_pubkey: str,
    timeout_daa: int,
) -> int:
    """Close fee rate (bps) of a recorded channel, from its open-time snapshot: 100 when its script public key is the
    current `channel.sil` covenant, 150 when it is the earlier 1.5 % covenant. No stored column or migration is needed:
    every channel row keeps `script_public_key`, `buyer_pubkey`, `merchant_pubkey` and `timeout_daa` from its open.

    If neither covenant reproduces the recorded script (only possible if the treasury address changed after the
    channel opened), the current 100 bps rate is returned and a warning is logged. The covenant itself still enforces
    its own rate on chain; this only affects the figures the gateway reports and its capacity reserve."""
    network = NETWORK_BYTE_BY_ID.get(settings.kaspa_network, NETWORK_BYTE)
    try:
        buyer = bytes.fromhex(buyer_pubkey.strip())
        merchant = bytes.fromhex(merchant_pubkey.strip())
    except ValueError:
        buyer = merchant = b""
    bps = (
        detect_channel_close_fee_bps(
            script_public_key.strip(), buyer, merchant, settings.kasgate_treasury_address, timeout_daa, network
        )
        if len(buyer) == 32 and len(merchant) == 32
        else None
    )
    if bps is None:
        logger.warning("channel close fee: recorded script matches no pinned covenant; using %d bps", CLOSE_FEE_BPS)
        return CLOSE_FEE_BPS
    return bps
