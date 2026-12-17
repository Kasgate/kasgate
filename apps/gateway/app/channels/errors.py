"""Typed errors of kasgate-channels-v1 (codes are part of the public contract)."""

from typing import Literal

ChannelErrorCode = Literal[
    "payout_not_p2pk_schnorr",
    "unsupported_price",
    "channels_disabled",
    "not_found_retry",
    "script_mismatch",
    "amount_mismatch",
    "no_covenant_id",
    "below_min_capacity",
    "channel_capacity_exceeds_beta_cap",
    "bad_voucher_encoding",
]

VoucherRejectCode = Literal[
    "channel_not_open",
    "covenant_mismatch",
    "bad_sequence",
    "bad_amount",
    "over_capacity",
    "too_close_to_timeout",
    "bad_signature",
]


class ChannelError(Exception):
    """A request-level channel error carrying the HTTP status the route must return."""

    def __init__(self, code: ChannelErrorCode, http_status: int, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code: ChannelErrorCode = code
        self.http_status = http_status
        self.detail = detail


class VoucherRejected(Exception):
    """A voucher failed the spec rules; the payment path answers 402 with this reason code."""

    def __init__(self, code: VoucherRejectCode, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code: VoucherRejectCode = code
        self.detail = detail
