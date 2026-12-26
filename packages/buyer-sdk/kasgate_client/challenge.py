"""Validation of a decoded 402 challenge. Runs before anything is signed."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from .constants import (
    DEFAULT_MIN_OUTPUT_SOMPI,
    FEE_BPS_V1,
    FEE_VERSION,
    HEADER_PAYMENT_REQUIRED,
    MAX_ADVERTISED_FEE_BPS,
    MIN_CHALLENGE_TTL_SECONDS,
    NETWORK_ADDRESS_PREFIX,
    NETWORK_MAINNET,
    X402_ASSET,
    X402_SCHEME,
    X402_VERSION,
)
from .exceptions import (
    ChallengeExpiredError,
    FeeSplitMismatchError,
    InvalidChallengeError,
    NetworkMismatchError,
    PriceCapExceededError,
    ProtocolMismatchError,
    UnexpectedRecipientError,
)
from .protocol import PaymentRequired, compute_fee_split


def decode_challenge(response: httpx.Response) -> PaymentRequired | None:
    """Return the decoded challenge, or None when the 402 carries no PAYMENT-REQUIRED header (not an x402 server)."""
    raw = response.headers.get(HEADER_PAYMENT_REQUIRED)
    if raw is None:
        return None
    try:
        return PaymentRequired.from_header(raw)
    except ValueError as exc:
        raise InvalidChallengeError(
            f"PAYMENT-REQUIRED header cannot be decoded: {exc}"
        ) from exc


def advertised_fee_bps(challenge: PaymentRequired, network: str) -> int:
    """The rate to validate the challenge's fee split against (dual-rate 402 handshake, fail closed).

    * `extra.feeVersion == 2`: `extra.feeBps` must be an integer in 0..150; that rate is used.
    * Any other `extra.feeVersion` value, or `feeBps` without `feeVersion`: refused.
    * No fee version (legacy v1 challenge): 150 bps on testnet-10. Mainnet is v2-only, so a legacy challenge is
      refused there.
    """
    extra = challenge.extra
    version = None if extra is None else extra.feeVersion
    bps = None if extra is None else extra.feeBps
    if version is None:
        if bps is not None:
            raise FeeSplitMismatchError("extra.feeBps is advertised without extra.feeVersion")
        if network == NETWORK_MAINNET:
            raise ProtocolMismatchError(
                "mainnet challenges must be fee version 2 (extra.feeVersion = 2); there is no 1.5 % fallback"
            )
        return FEE_BPS_V1
    if isinstance(version, bool) or version != FEE_VERSION:
        raise ProtocolMismatchError(f"unsupported extra.feeVersion {version!r}; expected {FEE_VERSION}")
    if isinstance(bps, bool) or not isinstance(bps, int) or not 0 <= bps <= MAX_ADVERTISED_FEE_BPS:
        raise FeeSplitMismatchError(
            f"extra.feeBps {bps!r} is outside 0..{MAX_ADVERTISED_FEE_BPS}; refusing to pay"
        )
    return bps


def validate_challenge(
    challenge: PaymentRequired,
    *,
    network: str,
    cap_sompi: int,
    min_output_sompi: int = DEFAULT_MIN_OUTPUT_SOMPI,
    now: datetime | None = None,
    pinned_fee_to: str | None = None,
    expected_pay_to: str | None = None,
) -> tuple[int, int]:
    """Validate the challenge and return (merchant_sompi, fee_sompi) recomputed locally.

    CONTRACT v2.1 split: fee = max(ceil(total * fee_bps / 10_000), min_output_sompi), merchant = total - fee, where
    fee_bps is the advertised `extra.feeBps` of a fee version 2 challenge (bounded 0..150, see
    `advertised_fee_bps`) or 150 for a legacy testnet-10 challenge, and both
    outputs must be >= min_output_sompi (the floor comes from DirectoryManifest.min_output_sompi; the contract
    default is 20_000_000). The challenge must also be unexpired (CONTRACT v2 `expiresAt`).

    Raises a subclass of InvalidChallengeError for protocol, network, fee-split, expiry or recipient problems and
    PriceCapExceededError when the total exceeds the circuit breaker. The cap is enforced on the recomputed total,
    never on a field the server could have forged independently of `amount`.
    """
    if challenge.x402Version != X402_VERSION:
        raise ProtocolMismatchError(
            f"unsupported x402Version {challenge.x402Version}; expected {X402_VERSION}"
        )
    if challenge.scheme != X402_SCHEME:
        raise ProtocolMismatchError(
            f"unsupported scheme {challenge.scheme!r}; expected {X402_SCHEME!r}"
        )
    if challenge.asset != X402_ASSET:
        raise ProtocolMismatchError(
            f"unsupported asset {challenge.asset!r}; expected {X402_ASSET!r}"
        )
    if challenge.network != network:
        raise NetworkMismatchError(
            f"challenge network {challenge.network!r} differs from client network {network!r}"
        )

    prefix = NETWORK_ADDRESS_PREFIX[network]
    for label, address in (
        ("payTo", challenge.payTo),
        ("feeTo", challenge.platformFee.feeTo),
    ):
        if not address.startswith(f"{prefix}:"):
            raise NetworkMismatchError(
                f"{label} must use the '{prefix}:' prefix on {network}"
            )

    current = now or datetime.now(timezone.utc)
    expires = (
        challenge.expiresAt
        if challenge.expiresAt.tzinfo is not None
        else challenge.expiresAt.replace(tzinfo=timezone.utc)
    )
    remaining = (expires - current).total_seconds()
    if remaining < MIN_CHALLENGE_TTL_SECONDS:
        raise ChallengeExpiredError(
            f"challenge expires at {challenge.expiresAt.isoformat()} ({remaining:.1f}s left); refusing to pay"
        )

    fee_bps = advertised_fee_bps(challenge, network)
    total = challenge.total_sompi
    try:
        merchant, fee = compute_fee_split(total, min_output_sompi, fee_bps)
    except ValueError as exc:
        raise FeeSplitMismatchError(
            f"amount {total} cannot be split (fee >= {min_output_sompi}, merchant >= {2 * min_output_sompi} sompi): {exc}"
        ) from exc
    if challenge.fee_sompi != fee:
        raise FeeSplitMismatchError(
            f"platformFee.feeAmount={challenge.fee_sompi} but max(ceil({total} * {fee_bps} / 10000), "
            f"{min_output_sompi}) = {fee}"
        )
    if merchant < 2 * min_output_sompi or fee < min_output_sompi:
        raise FeeSplitMismatchError(
            f"split {merchant}/{fee} puts an output below the minimum "
            f"(merchant {2 * min_output_sompi}, fee {min_output_sompi} sompi)"
        )
    if challenge.payTo == challenge.platformFee.feeTo:
        raise FeeSplitMismatchError(
            "payTo and feeTo are identical; the split would collapse into one recipient"
        )

    if (
        pinned_fee_to is not None
        and challenge.platformFee.feeTo != pinned_fee_to.strip().lower()
    ):
        raise UnexpectedRecipientError(
            "feeTo differs from the pinned platform treasury address"
        )
    if (
        expected_pay_to is not None
        and challenge.payTo != expected_pay_to.strip().lower()
    ):
        raise UnexpectedRecipientError(
            "payTo differs from the expected merchant address"
        )

    if total > cap_sompi:
        raise PriceCapExceededError(total, cap_sompi)
    return merchant, fee
