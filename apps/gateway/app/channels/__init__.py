"""kasgate-channels-v1 (testnet-10 only): params, open verification, voucher checks and the spend watcher.

The gateway holds no keys and never builds, signs or submits a transaction.
"""

from app.channels.chain import ChainLookup, ChannelNode, FundingOutput, PublicApiLookup, SpendingTx
from app.channels.covenant import (
    COMPILER_VERSION,
    MAX_MINER_FEE_SOMPI,
    MIN_CAPACITY_SOMPI,
    SAFETY_MARGIN_DAA,
    SOURCE_SHA256,
    TIMEOUT_DAA,
)
from app.channels.errors import ChannelError, VoucherRejected
from app.channels.opening import (
    ChannelOpenIn,
    VerifiedOpen,
    channel_address,
    expected_script_public_key,
    verify_open,
)
from app.channels.params import (
    ChannelParamsOut,
    assert_channels_allowed,
    channel_increment_sompi,
    channel_params,
    merchant_xonly_pubkey,
    recorded_channel_close_fee_bps,
)
from app.channels.payment import ChannelSnapshot, VoucherAccepted, VoucherIn, check_voucher, decode_voucher_header
from app.channels.status import CloseBy, CloseFigures, check_close_outputs, closable, close_by, close_fee, close_figures
from app.channels.voucher import MAX_FEE_BASE_SOMPI
from app.channels.watcher import (
    ChannelEventHook,
    ChannelStore,
    OpenChannelRef,
    classify_spend,
    run_channel_watcher,
    watch_once,
)

__all__ = [
    "COMPILER_VERSION",
    "MAX_FEE_BASE_SOMPI",
    "MAX_MINER_FEE_SOMPI",
    "MIN_CAPACITY_SOMPI",
    "SAFETY_MARGIN_DAA",
    "SOURCE_SHA256",
    "TIMEOUT_DAA",
    "ChainLookup",
    "ChannelError",
    "ChannelEventHook",
    "ChannelNode",
    "ChannelOpenIn",
    "ChannelParamsOut",
    "ChannelSnapshot",
    "ChannelStore",
    "CloseBy",
    "CloseFigures",
    "FundingOutput",
    "OpenChannelRef",
    "PublicApiLookup",
    "SpendingTx",
    "VerifiedOpen",
    "VoucherAccepted",
    "VoucherIn",
    "VoucherRejected",
    "assert_channels_allowed",
    "channel_address",
    "channel_increment_sompi",
    "channel_params",
    "check_voucher",
    "check_close_outputs",
    "classify_spend",
    "closable",
    "close_by",
    "close_fee",
    "close_figures",
    "decode_voucher_header",
    "expected_script_public_key",
    "merchant_xonly_pubkey",
    "recorded_channel_close_fee_bps",
    "run_channel_watcher",
    "verify_open",
    "watch_once",
]
