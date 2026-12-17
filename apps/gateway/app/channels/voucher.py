"""Voucher digest, fee rule and verifier for the KasGate one-way covenant channel (research, no funds).

Encodings (byte-identical to `research/channels/channel.sil`, which recomputes the digest on-chain and checks the
buyer's Schnorr signature over it with CSFS, `checkMsgSig` = OpCheckSigFromStack):

    message = network (1 byte) || covenant_id (32 bytes) || u64le(sequence) || u64le(settled_sompi)
    digest  = SHA256(TAG_HASH || TAG_HASH || message),  TAG_HASH = SHA256(b"KasGate-Channel-Voucher-v1")

This is the BIP-340 tagged-hash construction; neither SilverScript nor Kaspa defines a native tagged hash, so the
contract spells it out with `sha256`. `network` is 0x01 for mainnet and 0x02 for testnet-10. `sequence` must be below
2**63 because the script encodes it with OpNum2Bin (signed 8-byte numbers); below that bound the encoding equals u64
little-endian. `settled_sompi` must be in 1..MAX_FEE_BASE_SOMPI = (2**63 - 1 - 999) // 15, the
bound `channel.sil` enforces so that `settled * 15 + 999` cannot overflow int64, and `covenant_id` must not be the
all-zero id (an input without a covenant id resolves to 32 zero bytes in the script, which `channel.sil` rejects).

The verifier only ever sees public keys, digests and signatures. It cannot move funds.
"""

import asyncio
import hashlib
from enum import IntEnum
from typing import Annotated, Any, Final

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StrictInt

from app.bip340 import verify_schnorr

VOUCHER_TAG: Final = "KasGate-Channel-Voucher-v1"
FEE_FLOOR_SOMPI: Final = 20_000_000
MIN_OUTPUT_SOMPI: Final = 20_000_000
MAX_SCRIPT_INT: Final = 2**63 - 1
# (2**63 - 1 - 999) // 15: the largest `settled` with `settled * 15 + 999` inside int64 (== channel.sil MAX_FEE_BASE).
MAX_FEE_BASE_SOMPI: Final = (MAX_SCRIPT_INT - 999) // 15
ZERO_COVENANT_ID: Final = bytes(32)
_FEE_NUM: Final = 15
_FEE_DEN: Final = 1000
# The close fee rate the pinned channel.sil enforces on chain: 15 per mille = 150 bps = 1.5 %. It is compiled into
# the covenant (and pinned by SOURCE_SHA256), so it is the same on testnet-10 and mainnet; see
# docs/ops/MAINNET_BETA_CUTOVER_RUNBOOK.md.
CLOSE_FEE_BPS: Final = _FEE_NUM * 10_000 // _FEE_DEN


class ChannelNetwork(IntEnum):
    """One-byte network domain separator committed into every voucher."""

    MAINNET = 1
    TESTNET_10 = 2


class VoucherError(ValueError):
    """A voucher was rejected; `code` is a stable machine-readable reason."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _hex_to_bytes(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return bytes.fromhex(value)
        except ValueError as exc:
            raise ValueError("invalid hex") from exc
    return value


def _reject_zero_covenant_id(value: bytes) -> bytes:
    if value == ZERO_COVENANT_ID:
        raise ValueError("covenant_id must not be all zero")
    return value


Bytes32 = Annotated[bytes, BeforeValidator(_hex_to_bytes), Field(min_length=32, max_length=32)]
Bytes64 = Annotated[bytes, BeforeValidator(_hex_to_bytes), Field(min_length=64, max_length=64)]
Sompi = Annotated[StrictInt, Field(ge=0, le=MAX_SCRIPT_INT)]
PositiveSompi = Annotated[StrictInt, Field(gt=0, le=MAX_SCRIPT_INT)]
SettledSompi = Annotated[StrictInt, Field(ge=0, le=MAX_FEE_BASE_SOMPI)]
PositiveSettledSompi = Annotated[StrictInt, Field(gt=0, le=MAX_FEE_BASE_SOMPI)]


def close_fee(settled_sompi: int) -> int:
    """Treasury fee for a close: max(ceil(settled * 15 / 1000), 20_000_000), exact to the sompi."""
    if (
        isinstance(settled_sompi, bool)
        or not isinstance(settled_sompi, int)
        or not 0 <= settled_sompi <= MAX_FEE_BASE_SOMPI
    ):
        raise VoucherError("out_of_range", "settled_sompi outside 0..MAX_FEE_BASE_SOMPI")
    percent = -(-settled_sompi * _FEE_NUM // _FEE_DEN)
    return max(percent, FEE_FLOOR_SOMPI)


def voucher_message(network: ChannelNetwork, covenant_id: bytes, sequence: int, settled_sompi: int) -> bytes:
    """Exact preimage that is tag-hashed: network || covenant_id || u64le(sequence) || u64le(settled)."""
    if len(covenant_id) != 32:
        raise VoucherError("bad_covenant_id", "covenant_id must be 32 bytes")
    if covenant_id == ZERO_COVENANT_ID:
        raise VoucherError("bad_covenant_id", "covenant_id must not be all zero")
    if not 0 <= sequence <= MAX_SCRIPT_INT:
        raise VoucherError("out_of_range", "sequence outside 0..2**63-1")
    if not 0 <= settled_sompi <= MAX_FEE_BASE_SOMPI:
        raise VoucherError("out_of_range", "settled_sompi outside 0..MAX_FEE_BASE_SOMPI")
    return bytes([int(network)]) + covenant_id + sequence.to_bytes(8, "little") + settled_sompi.to_bytes(8, "little")


def voucher_digest(network: ChannelNetwork, covenant_id: bytes, sequence: int, settled_sompi: int) -> bytes:
    """BIP-340 style tagged hash of the voucher message (the 32 bytes the buyer signs and CSFS verifies)."""
    tag_hash = hashlib.sha256(VOUCHER_TAG.encode("ascii")).digest()
    message = voucher_message(network, covenant_id, sequence, settled_sompi)
    return hashlib.sha256(tag_hash + tag_hash + message).digest()


_STRICT = ConfigDict(strict=True, frozen=True, extra="forbid")


class ChannelParams(BaseModel):
    """Public facts the gateway recorded (and recompiled/verified) when the channel was opened."""

    model_config = _STRICT

    network: ChannelNetwork
    covenant_id: Annotated[Bytes32, AfterValidator(_reject_zero_covenant_id)]
    buyer_pubkey: Bytes32
    capacity_sompi: PositiveSompi
    price_sompi: PositiveSompi


class ChannelState(BaseModel):
    """Highest accepted voucher so far. `highest_sequence=None` means no voucher accepted yet."""

    model_config = _STRICT

    highest_sequence: Sompi | None = None
    settled_sompi: SettledSompi = 0


class Voucher(BaseModel):
    """A buyer-signed cumulative balance update sent with a call."""

    model_config = _STRICT

    sequence: Sompi
    settled_sompi: PositiveSettledSompi
    signature: Bytes64


class VoucherVerifier:
    """Stateless voucher checker; returns the new `ChannelState` or raises `VoucherError`."""

    def verify(self, channel: ChannelParams, state: ChannelState, voucher: Voucher) -> ChannelState:
        if state.highest_sequence is not None and voucher.sequence <= state.highest_sequence:
            raise VoucherError("stale_sequence", "sequence must be strictly greater than the highest accepted")
        if voucher.settled_sompi < state.settled_sompi:
            raise VoucherError("settled_decreased", "settled_sompi must not decrease")
        if voucher.settled_sompi - state.settled_sompi < channel.price_sompi:
            raise VoucherError("underpaid_call", "per-call increment is below the price")
        if voucher.settled_sompi > channel.capacity_sompi:
            raise VoucherError("over_capacity", "settled_sompi exceeds channel capacity")
        fee = close_fee(voucher.settled_sompi)
        if voucher.settled_sompi - fee < MIN_OUTPUT_SOMPI:
            raise VoucherError("close_infeasible", "payout after the treasury fee is below the minimum output")
        digest = voucher_digest(channel.network, channel.covenant_id, voucher.sequence, voucher.settled_sompi)
        if not verify_schnorr(digest, channel.buyer_pubkey, voucher.signature):
            raise VoucherError("bad_signature", "Schnorr signature does not verify against the buyer key")
        return ChannelState(highest_sequence=voucher.sequence, settled_sompi=voucher.settled_sompi)

    async def verify_async(self, channel: ChannelParams, state: ChannelState, voucher: Voucher) -> ChannelState:
        """Same as `verify`, off the event loop (pure-Python Schnorr verification costs a few milliseconds)."""
        return await asyncio.to_thread(self.verify, channel, state, voucher)
