"""Voucher header decoding and the pure per-call voucher check (03 calls it inside its row lock)."""

import base64
import binascii
import json
from typing import Annotated, Final, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from app.bip340 import verify_schnorr
from app.channels.covenant import MAX_MINER_FEE_SOMPI, SAFETY_MARGIN_DAA
from app.channels.errors import ChannelError, VoucherRejected
from app.channels.status import closable
from app.channels.voucher import (
    CLOSE_FEE_BPS,
    MAX_FEE_BASE_SOMPI,
    MAX_SCRIPT_INT,
    MIN_OUTPUT_SOMPI,
    ZERO_COVENANT_ID,
    ChannelNetwork,
    close_fee_for_bps,
    require_close_fee_bps,
    voucher_digest,
)
from app.fees import MIN_VAULT_CLOSE_SOMPI

MAX_HEADER_LENGTH: Final = 1024
_STRICT = ConfigDict(strict=True, frozen=True, extra="forbid")

Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


class VoucherIn(BaseModel):
    model_config = _STRICT

    covenant_id: Hex32
    sequence: Annotated[int, Field(ge=1, le=MAX_SCRIPT_INT)]
    settled_sompi: Annotated[int, Field(ge=1, le=MAX_FEE_BASE_SOMPI)]
    sig: Hex64


class ChannelSnapshot(BaseModel):
    model_config = _STRICT

    covenant_id: Hex32
    buyer_pubkey: Hex32
    capacity_sompi: Annotated[int, Field(ge=1, le=MAX_SCRIPT_INT)]
    open_daa: Annotated[int, Field(ge=0)]
    timeout_daa: Annotated[int, Field(ge=1)]
    last_sequence: Annotated[int, Field(ge=0)]
    last_settled_sompi: Annotated[int, Field(ge=0)]
    status: Literal["open", "closed", "refunded"]
    # Close fee rate of the channel's covenant: 100 bps (channel.sil) or 150 bps (a channel opened on the 1.5 % one).
    close_fee_bps: Annotated[int, AfterValidator(require_close_fee_bps)] = CLOSE_FEE_BPS


class VoucherAccepted(BaseModel):
    model_config = _STRICT

    sequence: int
    settled_sompi: int
    sig: Hex64
    fee_at_close_sompi: int
    closable: bool


def _jcs(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decode_voucher_header(value: str) -> VoucherIn:
    """Decode `X-KasGate-Channel-Voucher`: unpadded base64url of the canonical (JCS) JSON voucher."""
    if not value or len(value) > MAX_HEADER_LENGTH or "=" in value:
        raise ChannelError("bad_voucher_encoding", 402, "voucher header must be unpadded base64url")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
            raise ValueError("non-canonical base64url")
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ChannelError("bad_voucher_encoding", 402, "voucher header is not base64url JSON") from exc
    if not isinstance(payload, dict) or _jcs(payload) != raw:
        raise ChannelError("bad_voucher_encoding", 402, "voucher JSON must be a canonical (JCS) object")
    try:
        return VoucherIn.model_validate(payload)
    except ValidationError as exc:
        raise ChannelError("bad_voucher_encoding", 402, "voucher fields are malformed") from exc


def check_voucher(
    channel: ChannelSnapshot,
    voucher: VoucherIn,
    price_sompi: int,
    current_daa: int,
    network: int = ChannelNetwork.TESTNET_10,
) -> VoucherAccepted:
    """Apply the spec's pay rules in order; raise `VoucherRejected` with the first failing code. Pure, no I/O.

    `network`: the voucher network byte (0x02 testnet-10 default; 0x01 only for a gated-on mainnet gateway)."""
    if channel.status != "open":
        raise VoucherRejected("channel_not_open", "channel is not open")
    if voucher.covenant_id == ZERO_COVENANT_ID.hex() or channel.covenant_id == ZERO_COVENANT_ID.hex():
        raise VoucherRejected("covenant_mismatch", "the all-zero covenant id is never a valid channel")
    if voucher.covenant_id != channel.covenant_id:
        raise VoucherRejected("covenant_mismatch", "voucher is for another channel")
    if voucher.sequence != channel.last_sequence + 1:
        raise VoucherRejected("bad_sequence", f"sequence must be {channel.last_sequence + 1}")
    if voucher.settled_sompi != channel.last_settled_sompi + price_sompi:
        raise VoucherRejected("bad_amount", f"settled_sompi must be {channel.last_settled_sompi + price_sompi}")
    if voucher.settled_sompi > MAX_FEE_BASE_SOMPI:
        raise VoucherRejected("over_capacity", "settled_sompi exceeds the covenant fee-base bound")
    fee = close_fee_for_bps(voucher.settled_sompi, channel.close_fee_bps)
    if voucher.settled_sompi + fee + MIN_OUTPUT_SOMPI + MAX_MINER_FEE_SOMPI > channel.capacity_sompi:
        raise VoucherRejected("over_capacity", "channel capacity is exhausted")
    if current_daa >= channel.open_daa + channel.timeout_daa - SAFETY_MARGIN_DAA:
        raise VoucherRejected("too_close_to_timeout", "channel is too close to its refund window")
    digest = voucher_digest(
        ChannelNetwork(network), bytes.fromhex(voucher.covenant_id), voucher.sequence, voucher.settled_sompi
    )
    if not verify_schnorr(digest, bytes.fromhex(channel.buyer_pubkey), bytes.fromhex(voucher.sig)):
        raise VoucherRejected("bad_signature", "voucher signature does not verify against the buyer key")
    return VoucherAccepted(
        sequence=voucher.sequence,
        settled_sompi=voucher.settled_sompi,
        sig=voucher.sig,
        fee_at_close_sompi=fee,
        closable=(
            voucher.settled_sompi >= MIN_VAULT_CLOSE_SOMPI and closable(voucher.settled_sompi, channel.close_fee_bps)
        ),
    )
