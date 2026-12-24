"""Typed exceptions. Every error the SDK raises on purpose derives from KasGateError."""

from __future__ import annotations

from typing import Any

import httpx


class KasGateError(Exception):
    """Base class for all SDK errors."""


class ConfigurationError(KasGateError):
    """Invalid constructor or call arguments (bad key, bad network, bad cap, unreplayable body)."""


class InvalidChallengeError(KasGateError):
    """The 402 challenge is missing, undecodable, or internally inconsistent. Nothing was signed."""


class ProtocolMismatchError(InvalidChallengeError):
    """x402Version, scheme or asset is not the one this SDK implements."""


class NetworkMismatchError(InvalidChallengeError):
    """The challenge network or an address prefix differs from the client's network."""


class FeeSplitMismatchError(InvalidChallengeError):
    """platformFee.feeAmount differs from max(ceil(amount * 150 / 10_000), min_output_sompi), or an output would be
    below the min_output_sompi floor."""


class ChallengeExpiredError(InvalidChallengeError):
    """The challenge's expiresAt has passed (or is too close to pay in time). Nothing was signed."""


class UnexpectedRecipientError(InvalidChallengeError):
    """payTo or feeTo differs from the address the caller pinned."""


class PriceDriftExceededError(KasGateError):
    """The gateway rejected the request with HTTP 409 because live price exceeded the buyer's price pin."""

    def __init__(
        self,
        message: str,
        *,
        quoted_price_sompi: int | None = None,
        expected_price_sompi: int | None = None,
        max_allowed_price_sompi: int | None = None,
        response: httpx.Response | None = None,
    ) -> None:
        super().__init__(message)
        self.quoted_price_sompi = quoted_price_sompi
        self.expected_price_sompi = expected_price_sompi
        self.max_allowed_price_sompi = max_allowed_price_sompi
        self.response = response


class PriceCapExceededError(KasGateError):
    """The quoted price exceeds the client-side circuit breaker. Nothing was signed."""

    def __init__(self, amount_sompi: int, cap_sompi: int) -> None:
        super().__init__(
            f"quoted price {amount_sompi} sompi exceeds the spend cap of {cap_sompi} sompi"
        )
        self.amount_sompi = amount_sompi
        self.cap_sompi = cap_sompi


def _sompi_to_kas_str(sompi: int) -> str:
    whole, frac = divmod(sompi, 100_000_000)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:08d}".rstrip("0")


class LocalSpendCapError(KasGateError):
    """Client-side local spend cap exceeded (max_per_call or daily_limit). Nothing was signed."""

    def __init__(
        self,
        *,
        cap_kind: str,
        amount_sompi: int,
        cap_sompi: int,
        spent_today_sompi: int | None = None,
    ) -> None:
        self.cap_kind = cap_kind
        self.amount_sompi = amount_sompi
        self.cap_sompi = cap_sompi
        self.spent_today_sompi = spent_today_sompi
        self.amount_kas = _sompi_to_kas_str(amount_sompi)
        self.cap_kas = _sompi_to_kas_str(cap_sompi)
        self.spent_today_kas = (
            _sompi_to_kas_str(spent_today_sompi)
            if spent_today_sompi is not None
            else None
        )
        if cap_kind == "max_per_call":
            msg = (
                f"local spend cap exceeded (max_per_call): payment {self.amount_kas} KAS "
                f"({amount_sompi} sompi) exceeds max per-call limit of {self.cap_kas} KAS "
                f"({cap_sompi} sompi)"
            )
        else:
            spent_str = self.spent_today_kas or "0"
            msg = (
                f"local spend cap exceeded (daily_limit): payment {self.amount_kas} KAS "
                f"({amount_sompi} sompi) plus spent today {spent_str} KAS exceeds UTC daily "
                f"limit of {self.cap_kas} KAS ({cap_sompi} sompi)"
            )
        super().__init__(msg)


class InsufficientFundsError(KasGateError):
    """The payer address cannot fund price plus network fee."""


class DustChangeError(InsufficientFundsError):
    """Every UTXO of the payer was used and the change would still be in (0, 30_000_000) sompi. CONTRACT v2.3 forbids
    small change (storage mass), and the SDK never donates it to the miner fee."""


class TransactionBuildError(KasGateError):
    """The payment transaction could not be built safely (fragmented UTXOs, fee too high, wrong output layout)."""


class NetworkFeeTooHighError(TransactionBuildError):
    """The miner fee for the transaction exceeds max_network_fee_sompi."""

    def __init__(self, fee_sompi: int, cap_sompi: int) -> None:
        super().__init__(
            f"network fee {fee_sompi} sompi exceeds max_network_fee_sompi={cap_sompi}"
        )
        self.fee_sompi = fee_sompi
        self.cap_sompi = cap_sompi


class RpcError(KasGateError):
    """Kaspa node RPC failure while fetching UTXOs."""


_SETTLEMENT_RECEIPT_HEADERS = (
    "PAYMENT-RESPONSE",
    "X-KasGate-Receipt",
    "X-KasGate-Prepaid-Receipt",
)


def maybe_settled(response: httpx.Response | None) -> bool | None:
    """Settlement state of a paid send the SDK quarantined: True with a settlement receipt header, else None (maybe)."""
    return True if carries_settlement_receipt(response) else None


def mark_payment_in_flight(exc: BaseException) -> None:
    """Record on a (foreign) exception that a signed payment may already have been sent when it was raised."""
    try:
        exc.payment_in_flight = True  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - exceptions with __slots__
        pass


def settlement_of(exc: BaseException) -> bool | None:
    """Tri-state settlement of the payment behind a failed paid call: True (settled), None (maybe) or False.

    Budget callers must treat anything but False as spent: undercounting a spend cap is the unsafe direction.
    Cancellations and transport errors raised after the SDK signed and sent a payment are None.
    """
    settled = getattr(exc, "settled", False)
    if settled is True:
        return True
    if settled is None or getattr(exc, "payment_in_flight", False) is True:
        return None
    return False


def carries_settlement_receipt(response: httpx.Response | None) -> bool:
    """True when the response carries PAYMENT-RESPONSE, X-KasGate-Receipt or X-KasGate-Prepaid-Receipt.

    The gateway sets these only after it settled (or debited) the payment and strips any copy an upstream plants, so
    a paid send that ended in an error but carries one of them still spent the money.
    """
    return response is not None and any(
        name in response.headers for name in _SETTLEMENT_RECEIPT_HEADERS
    )


class PaymentRejectedError(KasGateError):
    """The gateway answered the paid retry with an error (usually 402). The tx was not accepted as payment.

    `settled` is tri-state. True when the answer carries a settlement receipt (see `carries_settlement_receipt`): the
    payment went through. None (maybe) when the SDK quarantined the signed tx without a receipt (`payment_in_flight`,
    e.g. 409 payment_replayed, a 503 without a receipt, tx_rejected): the funds may be spent. False otherwise (e.g.
    payment_expired, insufficient_balance: nothing was broadcast or debited). A caller that reserved budget must
    commit the reservation on True and on None, not release it.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        response: httpx.Response | None = None,
        *,
        payment_in_flight: bool = False,
    ) -> None:
        super().__init__(f"payment rejected ({status_code} {code}): {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.response = response
        self.payment_in_flight = payment_in_flight

    @property
    def settled(self) -> bool | None:
        if carries_settlement_receipt(self.response):
            return True
        return None if self.payment_in_flight else False


class PaymentReplayedError(PaymentRejectedError):
    """409 payment_replayed: the txId was already presented."""


class PaymentExpiredError(PaymentRejectedError):
    """402 payment_expired: the gateway no longer knows the challenge nonce. The SDK re-challenges once before
    raising this, and a transaction is never broadcast for an expired nonce."""


class InsufficientPrepaidBalanceError(PaymentRejectedError):
    """402 insufficient_balance (CONTRACT v2.11): the prepaid balance at this merchant does not cover the call.
    Nothing was debited; deposit more with `prepaid_deposit` and retry."""


class InvalidBalanceSignatureError(PaymentRejectedError):
    """401 invalid_balance_signature: a buyer-signed read (GET /v1/prepaid/balance or GET /v1/prepaid/refunds/status)
    was unsigned, had an invalid signature, was outside the ±300 s window, or used the other read's Purpose.
    Nothing was revealed and nothing was spent."""


class PaymentStatusUnknownError(KasGateError):
    """The signed request failed after the payment may have been sent; the gateway may still settle and deliver.

    Recover the result with GET /v1/receipts/{tx_id} or by retrying the same request (the gateway treats
    the txid as idempotent). `tx_id` is the transaction the SDK signed and sent. `settled` is always None (maybe):
    the SDK quarantined the tx, so a caller that reserved budget must commit the reservation, not release it.
    """

    def __init__(self, message: str, tx_id: str) -> None:
        super().__init__(message)
        self.tx_id = tx_id
        self.settled: bool | None = None
        self.payment_in_flight = True

    @classmethod
    def after_signed_request(cls, tx_id: str) -> PaymentStatusUnknownError:
        return cls(
            f"paid request failed after the payment may have been sent (txid {tx_id}). "
            f"The gateway may still settle and deliver; recover the result with GET /v1/receipts/{tx_id} "
            f"or by retrying the same request (idempotent for this txid).",
            tx_id=tx_id,
        )


class PaymentReceiptError(KasGateError):
    """The paid retry succeeded but PAYMENT-RESPONSE is missing, invalid or does not match the tx we signed.

    The funds may have been spent; `response` carries whatever the server returned and `tx_id` the id we signed.
    """

    def __init__(
        self,
        message: str,
        response: httpx.Response | None = None,
        tx_id: str | None = None,
        *,
        payment_in_flight: bool = False,
    ) -> None:
        super().__init__(message)
        self.response = response
        self.tx_id = tx_id
        self.payment_in_flight = payment_in_flight

    @property
    def settled(self) -> bool | None:
        """True with a settlement receipt header; None (maybe) when the SDK quarantined the tx; else False."""
        if carries_settlement_receipt(self.response):
            return True
        return None if self.payment_in_flight else False


class ResponseHashMismatchError(KasGateError):
    """X-KasGate-Response-Hash was present but did not match the SHA-256 of the raw response body.

    Raised only when `verify_response_hash` is true. A header that is not 64 lowercase hex characters is also a
    mismatch. The funds may already have been settled; `response_sha256` is the digest of the body as received and
    `response_hash_header` is the header value.
    """

    def __init__(
        self, response_sha256: str, response_hash_header: str, *, settled: bool = False
    ) -> None:
        super().__init__(
            f"X-KasGate-Response-Hash {response_hash_header!r} does not match SHA-256 of the response body "
            f"{response_sha256}"
        )
        self.response_sha256 = response_sha256
        self.response_hash_header = response_hash_header
        # True when the response carried PAYMENT-RESPONSE, X-KasGate-Receipt or X-KasGate-Prepaid-Receipt: the payment
        # went through, so a caller that reserved budget must commit it.
        self.settled = settled


def error_details(response: httpx.Response) -> tuple[str, str]:
    """Extract (code, message) from an X402ErrorBody JSON body, tolerating anything else."""
    try:
        body: Any = response.json()
    except ValueError:
        return "unknown", response.text[:200]
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        body = body["detail"]
    if isinstance(body, dict):
        return str(body.get("error", "unknown")), str(body.get("message", ""))[:500]
    return "unknown", str(body)[:200]


class ReceiptInvalid(KasGateError):
    """The kasgate-receipt-v1 object is missing required fields, fails the body hash, or has an invalid signature.

    `settled` is False when the receipt is checked on its own (e.g. `verify_receipt` called directly). The client sets
    it True when the check runs on a paid call whose PAYMENT-RESPONSE (or prepaid receipt) was already accepted, and
    None (maybe) when the tx was quarantined without a receipt header: budget callers commit unless it is False.
    """

    settled: bool | None = False


class ReceiptMissing(KasGateError):
    """verify_receipt was requested but no receipt was found in the header, the trailer, or GET /v1/receipts/{txid}.

    `settled` as for `ReceiptInvalid`: it is set by the client on a paid call (True, or None when quarantined).
    """

    settled: bool | None = False


class ChannelError(KasGateError):
    """Base class for kasgate-channels-v1 errors (covenant payment channels, testnet-10)."""


class ChannelNetworkError(ChannelError):
    """The requested network is refused (mainnet without an explicit opt-in) or unsupported by channels-v1."""


class ChannelProtocolError(ChannelError):
    """Gateway params or a gateway answer differ from the pinned channels-v1 contract. Nothing was signed or sent."""


class ChannelCapacityError(ChannelError):
    """A voucher would exceed what the channel can settle (capacity rule) or the per-call spend cap. Nothing signed."""


class ChannelStateError(ChannelError):
    """Persisted channel state is missing, corrupt, locked by another process, or disagrees with the gateway."""


class ChannelNotClosableError(ChannelError):
    """The channel cannot be closed (not open, no voucher yet, or settled below the 0.4 KAS threshold)."""


class ChannelRefundNotAvailableError(ChannelError):
    """The refund timeout has not elapsed yet (UTXO age < timeout_daa). No transaction was built."""


class ChannelTransactionError(ChannelError):
    """Building, funding or broadcasting a channel transaction failed."""


class ChannelVoucherRejectedError(PaymentRejectedError):
    """402 channel_payment_rejected: the gateway did not accept the voucher; `code` is its `reason`."""


class ChannelExpiringError(ChannelError):
    """The channel is within the safety margin of its refund window (virtual DAA >= open_daa + timeout_daa - 36000).
    No voucher was signed and no state changed."""


class ChannelSnapshotMissingError(ChannelError):
    """The merchant API did not return `merchant_pubkey` and `script_public_key` for the channel. The close is refused;
    the SDK never falls back to live gateway params."""


class PrivateError(KasGateError):
    """Base class of Private 402 (kasgate-private-402-v1) errors. Messages never carry plaintext or key material."""


class PrivateModeUnavailable(PrivateError):
    """`private_mode` is on but the endpoint publishes no usable `private402` key. Nothing was sent to the endpoint."""


class PrivateKeyMismatch(PrivateError):
    """A published `private402` copy is malformed, two visible copies differ, or a pinned key differs: fail closed."""


class PrivateEnvelopeInvalid(PrivateError):
    """An envelope or its inner `{h, b}` message is malformed, or decryption/AAD verification failed."""


class PrivateResponseInvalid(PrivateError):
    """The response to an encrypted request is not a valid encrypted response (CONTRACTS SDK fail-closed rule).

    Raised for any non-402 response that lacks `X-KasGate-Encrypted: 1` or that fails decryption or AAD
    verification. The body is never returned as data (and the response object is not attached). `status` is the HTTP
    status; `code` is the plaintext gateway error code when there was one (e.g. `private_envelope_invalid`,
    `private_not_enabled`), otherwise None. `settled` is True when the response carried PAYMENT-RESPONSE,
    X-KasGate-Receipt or X-KasGate-Prepaid-Receipt: the payment went through, so a caller that reserved budget must
    commit it.
    """

    def __init__(
        self, status: int, code: str | None, reason: str, *, settled: bool = False
    ) -> None:
        detail = f"HTTP {status}" + (f" {code}" if code else "")
        super().__init__(f"invalid Private 402 response ({detail}): {reason}")
        self.status = status
        self.code = code
        self.reason = reason
        self.settled = settled
