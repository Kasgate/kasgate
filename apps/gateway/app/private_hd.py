"""kasgate-private-402-v1 HD-derived seller receive addresses (Phase 4A PR 3, testnet-10 only).

The seller publishes a watch-only account xpub (m/44'/111111'/0'). For each on-chain 402 (and GET /v1/quote) of a
private endpoint that is not prepaid_only, and for each channel params handout, the gateway atomically allocates the
next index i of `endpoints.private_hd_next_index` and derives the non-hardened child m/0/i as a kaspatest: P2PK
address. Indexes are never reused; unpaid 402s burn indexes and gaps are allowed. Past 2^31-1 nothing is derived
(503 private_addresses_exhausted). The gateway never holds a seed or a private key.
"""

import json
import logging
from dataclasses import dataclass
from typing import Final

from kaspa import XPub
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_object_session

from app.config import get_settings
from app.models import PRIVATE_HD_INDEX_MAX, Endpoint
from app.private402 import PRIVATE_402_NETWORK

logger = logging.getLogger(__name__)

# kaspa 2.1.0 takes the network type string "testnet" (not "testnet-10") and encodes a kaspatest: address.
DERIVATION_NETWORK: Final = "testnet"
DERIVED_ADDRESS_PREFIX: Final = "kaspatest:"
ACCOUNT_DEPTH: Final = 3
ACCOUNT_CHILD_NUMBER: Final = 0x80000000
# Channel params binding: merchant_pubkey handed out by GET /v1/channels/params -> its index, until POST /v1/channels.
CHANNEL_BINDING_PREFIX: Final = "kasgate:private:channel:"
CHANNEL_BINDING_TTL_SECONDS: Final = 86_400


class PrivateAddressError(Exception):
    """No derived address can be issued (503). `error` is the machine-readable code."""

    def __init__(self, error: str, message: str) -> None:
        super().__init__(message)
        self.error = error
        self.message = message


class PrivateAddressesExhausted(PrivateAddressError):
    def __init__(self) -> None:
        super().__init__(
            "private_addresses_exhausted",
            "this Private 402 endpoint has used every derivation index (0..2^31-1); the seller must rotate its xpub",
        )


class PrivateAddressesUnavailable(PrivateAddressError):
    def __init__(self, message: str = "a derived Private 402 receive address is temporarily unavailable") -> None:
        super().__init__("service_unavailable", message)


@dataclass(frozen=True)
class DerivedAddress:
    """The child m/0/index of the seller's account xpub: kaspatest: P2PK address and its 32-byte x-only key (hex)."""

    index: int
    address: str
    xonly_pubkey: str

    def record(self) -> dict[str, object]:
        """The JSON object stored next to a nonce, offer or channel params binding."""
        return {"index": self.index, "address": self.address, "xonlyPubkey": self.xonly_pubkey}

    @classmethod
    def from_record(cls, value: object) -> "DerivedAddress":
        """Parse `record()`; raises ValueError on anything else."""
        if not isinstance(value, dict) or set(value) != {"index", "address", "xonlyPubkey"}:
            raise ValueError("not a derived address record")
        index, address, xonly = value["index"], value["address"], value["xonlyPubkey"]
        if not isinstance(address, str) or not address.startswith(DERIVED_ADDRESS_PREFIX):
            raise ValueError("derived address record has a bad address")
        if not isinstance(xonly, str) or len(xonly) != 64 or xonly.strip("0123456789abcdef"):
            raise ValueError("derived address record has a bad x-only key")
        return cls(index=check_index(index), address=address, xonly_pubkey=xonly)


def uses_derived_addresses(endpoint: Endpoint) -> bool:
    """A Private 402 endpoint that takes on-chain payments or channels. prepaid_only private endpoints get none."""
    return endpoint.private_402_enabled and not endpoint.prepaid_only


def check_index(index: object) -> int:
    """A strict integer in 0..2^31-1 (bool, float and out-of-range values are refused)."""
    if type(index) is not int or not 0 <= index <= PRIVATE_HD_INDEX_MAX:
        raise ValueError("derivation index must be an integer in 0..2^31-1")
    return index


def derive_receive_address(xpub: str, index: int) -> DerivedAddress:
    """Child m/0/index of the account xpub with kaspa 2.1.0: `XPub(s).derive_path("m/0/i")`, then
    `.to_address("testnet")`. Refuses anything but testnet-10 and anything but an account-level key."""
    i = check_index(index)
    if get_settings().kaspa_network != PRIVATE_402_NETWORK:
        raise PrivateAddressesUnavailable("Private 402 derived addresses are available on kaspa:testnet-10 only")
    try:
        account = XPub(xpub)
        if account.depth != ACCOUNT_DEPTH or account.child_number != ACCOUNT_CHILD_NUMBER:
            raise PrivateAddressesUnavailable("the endpoint's private_hd_xpub is not an account-level key")
        key = account.derive_path(f"m/0/{i}").to_public_key()
        address = key.to_address(DERIVATION_NETWORK).to_string()
        xonly = key.to_x_only_public_key().to_string().lower()
    except PrivateAddressesUnavailable:
        raise
    except Exception as exc:  # kaspa raises its own exception types for unusable keys and paths
        raise PrivateAddressesUnavailable("the endpoint's private_hd_xpub cannot derive receive addresses") from exc
    if not address.startswith(DERIVED_ADDRESS_PREFIX) or len(xonly) != 64:
        raise PrivateAddressesUnavailable("the derived key is not a kaspatest: P2PK address")
    return DerivedAddress(index=i, address=address, xonly_pubkey=xonly)


def _engine_of(endpoint: Endpoint) -> AsyncEngine:
    session = async_object_session(endpoint)
    bind = None if session is None else session.bind
    if not isinstance(bind, AsyncEngine):
        raise PrivateAddressesUnavailable()
    return bind


async def allocate_derived_address(endpoint: Endpoint) -> DerivedAddress:
    """Atomically take the next index of `endpoint` and derive its address.

    One conditional UPDATE ... RETURNING, committed on its own connection before anything is issued, so concurrent
    402s never share an index and a later failure only leaves a gap. The xpub comes from the same row version as
    the index. Raises PrivateAddressesExhausted past 2^31-1 and PrivateAddressesUnavailable otherwise.
    """
    async with AsyncSession(_engine_of(endpoint), expire_on_commit=False) as session:
        row = (
            await session.execute(
                update(Endpoint)
                .where(
                    Endpoint.id == endpoint.id,
                    Endpoint.private_402_enabled.is_(True),
                    Endpoint.prepaid_only.is_(False),
                    Endpoint.private_hd_xpub.is_not(None),
                    Endpoint.private_hd_next_index <= PRIVATE_HD_INDEX_MAX,
                )
                .values(private_hd_next_index=Endpoint.private_hd_next_index + 1)
                .returning(Endpoint.private_hd_next_index, Endpoint.private_hd_xpub)
                .execution_options(synchronize_session=False)
            )
        ).one_or_none()
        if row is None:
            await session.rollback()
            next_index = (
                await session.execute(select(Endpoint.private_hd_next_index).where(Endpoint.id == endpoint.id))
            ).scalar_one_or_none()
            if next_index is not None and next_index > PRIVATE_HD_INDEX_MAX:
                raise PrivateAddressesExhausted()
            raise PrivateAddressesUnavailable()
        await session.commit()
    allocated, xpub = row
    if xpub is None:
        raise PrivateAddressesUnavailable()
    return derive_receive_address(xpub, int(allocated) - 1)


# ---------------------------------------------------------------- channel params binding


def merchant_key_matches(endpoint: Endpoint, derived: DerivedAddress) -> bool:
    """True when the endpoint's CURRENT xpub still derives `derived` at its index, so the seller can find the channel
    key by its own m/0/i lookup (L-A) and sign the close. False after an xpub change or on any derivation error."""
    if endpoint.private_hd_xpub is None:
        return False
    try:
        return derive_receive_address(endpoint.private_hd_xpub, derived.index) == derived
    except PrivateAddressError:
        return False



def channel_binding_key(slug: str, merchant_pubkey: str) -> str:
    return f"{CHANNEL_BINDING_PREFIX}{slug}:{merchant_pubkey}"


async def bind_channel_params(redis: Redis, slug: str, derived: DerivedAddress) -> None:
    """Remember which index a handed-out `merchant_pubkey` belongs to until POST /v1/channels. Raises RedisError."""
    await redis.set(
        channel_binding_key(slug, derived.xonly_pubkey),
        json.dumps(derived.record(), sort_keys=True),
        ex=CHANNEL_BINDING_TTL_SECONDS,
    )


async def load_channel_binding(redis: Redis, slug: str, merchant_pubkey: str) -> DerivedAddress | None:
    """The derived key handed out for `merchant_pubkey` on `slug`, or None. Raises RedisError."""
    raw = await redis.get(channel_binding_key(slug, merchant_pubkey))
    if raw is None:
        return None
    try:
        derived = DerivedAddress.from_record(json.loads(raw))
    except ValueError:
        logger.error("stored channel params binding for %s is unreadable", slug)
        return None
    return derived if derived.xonly_pubkey == merchant_pubkey else None


async def drop_channel_binding(redis: Redis, slug: str, merchant_pubkey: str) -> None:
    """Consume the binding once the channel row is stored (the unique index still blocks a second channel)."""
    await redis.delete(channel_binding_key(slug, merchant_pubkey))
