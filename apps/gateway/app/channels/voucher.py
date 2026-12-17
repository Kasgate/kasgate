"""Voucher digest, fee rule and verifier for the KasGate one-way covenant channel (research, no funds).

Encodings (byte-identical to `research/channels/channel.sil`, which recomputes the digest on-chain and checks the
buyer's Schnorr signature over it with CSFS, `checkMsgSig` = OpCheckSigFromStack):

    message = network (1 byte) || covenant_id (32 bytes) || u64le(sequence) || u64le(settled_sompi)
    digest  = SHA256(TAG_HASH || TAG_HASH || message),  TAG_HASH = SHA256(b"KasGate-Channel-Voucher-v1")

This is the BIP-340 tagged-hash construction; neither SilverScript nor Kaspa defines a native tagged hash, so the
contract spells it out with `sha256`. `network` is 0x01 for mainnet and 0x02 for testnet-10. `sequence` must be below
2**63 because the script encodes it with OpNum2Bin (signed 8-byte numbers); below that bound the encoding equals u64
little-endian. `settled_sompi` must be in 1..MAX_FEE_BASE_SOMPI = (2**63 - 1 - 999) // 15, the
bound both channel covenants enforce so that `settled * fee_num + 999` cannot overflow int64, and `covenant_id` must
not be the all-zero id (an input without a covenant id resolves to 32 zero bytes in the script, which `channel.sil`
rejects).

Close fee: new channels compile `channel.sil`, which charges 1.0 % (100 bps) with a 0.2 KAS floor, the same rate as the
GateKeeper fee. Channels opened on the earlier `channel_v1_150bps.sil` covenant keep closing at their agreed 1.5 %
(150 bps) with the same floor; `close_fee_for_bps` computes either, and `app.channels.covenant` tells them apart by the
channel's recorded script public key.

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
# (2**63 - 1 - 999) // 15: the largest `settled` with `settled * 15 + 999` inside int64 (== MAX_FEE_BASE in both
# channel covenants). Kept at the 1.5 % covenant's bound so legacy and new channels share one voucher range; the
# 1.0 % covenant's `settled * 10 + 999` is further inside int64 for every allowed `settled`.
MAX_FEE_BASE_SOMPI: Final = (MAX_SCRIPT_INT - 999) // 15
ZERO_COVENANT_ID: Final = bytes(32)
_FEE_NUM: Final = 10
_FEE_DEN: Final = 1000
# The close fee rate the pinned channel.sil enforces on chain: 10 per mille = 100 bps = 1.0 % (the GateKeeper rate). It
# is compiled into the covenant (and pinned by SOURCE_SHA256), so it is the same on testnet-10 and mainnet; see
# docs/ops/MAINNET_BETA_CUTOVER_RUNBOOK.md.
CLOSE_FEE_BPS: Final = _FEE_NUM * 10_000 // _FEE_DEN
# Channels opened on the earlier covenant (channel_v1_150bps.sil) close at 15 per mille = 150 bps = 1.5 %.
LEGACY_CLOSE_FEE_BPS: Final = 150
SUPPORTED_CLOSE_FEE_BPS: Final = frozenset({CLOSE_FEE_BPS, LEGACY_CLOSE_FEE_BPS})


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


def require_close_fee_bps(fee_bps: object) -> int:
    """`fee_bps` if it is the close fee rate of a known channel covenant (100 or 150); `ValueError` otherwise."""
    if isinstance(fee_bps, bool) or not isinstance(fee_bps, int) or fee_bps not in SUPPORTED_CLOSE_FEE_BPS:
        raise ValueError(f"close fee rate must be one of {sorted(SUPPORTED_CLOSE_FEE_BPS)} bps")
    return fee_bps


def close_fee_for_bps(settled_sompi: int, fee_bps: int) -> int:
    """Treasury fee for a close on a covenant charging `fee_bps`: max(ceil(settled * fee_bps / 10_000), 20_000_000).

    100 bps is `(settled * 10 + 999) / 1000` in `channel.sil`; 150 bps is `(settled * 15 + 999) / 1000` in
    `channel_v1_150bps.sil`. Exact to the sompi."""
    if (
        isinstance(settled_sompi, bool)
        or not isinstance(settled_sompi, int)
        or not 0 <= settled_sompi <= MAX_FEE_BASE_SOMPI
    ):
        raise VoucherError("out_of_range", "settled_sompi outside 0..MAX_FEE_BASE_SOMPI")
    try:
        bps = require_close_fee_bps(fee_bps)
    except ValueError as exc:
        raise VoucherError("bad_fee_rate", str(exc)) from exc
    percent = -(-settled_sompi * bps // 10_000)
    return max(percent, FEE_FLOOR_SOMPI)


def close_fee(settled_sompi: int, fee_bps: int = CLOSE_FEE_BPS) -> int:
    """Treasury fee for a close: max(ceil(settled * 10 / 1000), 20_000_000) on the current covenant (pass
    `fee_bps=LEGACY_CLOSE_FEE_BPS` for a channel opened on the 1.5 % covenant), exact to the sompi."""
    return close_fee_for_bps(settled_sompi, fee_bps)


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
    close_fee_bps: Annotated[StrictInt, AfterValidator(require_close_fee_bps)] = CLOSE_FEE_BPS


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
        fee = close_fee_for_bps(voucher.settled_sompi, channel.close_fee_bps)
        if voucher.settled_sompi - fee < MIN_OUTPUT_SOMPI:
            raise VoucherError("close_infeasible", "payout after the treasury fee is below the minimum output")
        digest = voucher_digest(channel.network, channel.covenant_id, voucher.sequence, voucher.settled_sompi)
        if not verify_schnorr(digest, channel.buyer_pubkey, voucher.signature):
            raise VoucherError("bad_signature", "Schnorr signature does not verify against the buyer key")
        return ChannelState(highest_sequence=voucher.sequence, settled_sompi=voucher.settled_sompi)

    async def verify_async(self, channel: ChannelParams, state: ChannelState, voucher: Voucher) -> ChannelState:
        """Same as `verify`, off the event loop (pure-Python Schnorr verification costs a few milliseconds)."""
        return await asyncio.to_thread(self.verify, channel, state, voucher)
