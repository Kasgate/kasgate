"""Wave 4B (PR-4B-2): destination-chain stablecoin arrival verification protocol.

A ``DestinationVerifier`` proves that a stablecoin transfer (Base USDC, TRC20 USDT, or the deterministic TN10 mock)
reached the merchant's destination address with enough value and confirmations. Every implementation returns a
``DestinationArrivalProof`` and never raises for bad input, bad replies or transport trouble: ``verified`` is True
only when every check passed, otherwise ``failure_reason`` names the first failed check.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from typing import Final, Literal, Protocol, runtime_checkable

from app.settlement_verifier._common import MAX_UINT256, SettlementVerificationError

STABLECOIN_DECIMALS: Final = 6
DEFAULT_MIN_CONFIRMATIONS: Final = 12
MAX_CONFIRMATIONS: Final = 1_000_000
_ATOMIC_SCALE: Final = Decimal(10) ** STABLECOIN_DECIMALS
_QUANTUM: Final = Decimal(1).scaleb(-STABLECOIN_DECIMALS)
_PLAIN_DECIMAL_RE: Final = re.compile(r"[0-9]+(?:\.[0-9]+)?")  # ASCII digits only

Rounding = Literal["exact", "up", "down"]


@dataclass(frozen=True, slots=True)
class DestinationArrivalProof:
    """Result of a destination-chain arrival check. ``verified`` is True only when ``failure_reason is None``.

    ``amount_atomic`` is the summed value of every matching transfer to the recipient (6-decimal atomic units).
    """

    rail: str
    tx_hash: str
    token_contract: str
    recipient: str
    amount_atomic: int
    block_number: int
    confirmations: int
    verified: bool
    failure_reason: str | None = None

    def raise_for_failure(self) -> DestinationArrivalProof:
        """Return ``self`` when verified, else raise ``SettlementVerificationError(failure_reason)``."""
        if not self.verified:
            reason = self.failure_reason or "unverified"
            raise SettlementVerificationError(reason, f"{self.rail} arrival not verified: {reason}")
        return self


@runtime_checkable
class DestinationVerifier(Protocol):
    """Read-only destination-chain arrival verifier."""

    @property
    def rail(self) -> str:
        """Rail label: ``base_usdc``, ``tron_trc20_usdt`` or ``mock``."""
        ...

    async def verify_arrival(
        self,
        *,
        tx_hash: str,
        merchant_destination_address: str,
        expected_amount_atomic: int,
        min_confirmations: int = DEFAULT_MIN_CONFIRMATIONS,
        expected_sender: str | None = None,
        min_block_number: int | None = None,
    ) -> DestinationArrivalProof:
        """Prove ``tx_hash`` moved at least ``expected_amount_atomic`` of the rail's token to the merchant.

        ``expected_sender`` (optional) restricts counted transfers to those whose indexed ``from`` is that address;
        ``min_block_number`` (optional) rejects a transaction mined before that block (``block_before_minimum``).
        """
        ...


def decimal_to_atomic(
    amount: Decimal | str | int, *, decimals: int = STABLECOIN_DECIMALS, rounding: Rounding = "exact"
) -> int:
    """A positive stablecoin amount as integer atomic units for a token with ``decimals`` decimal places."""
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 36:
        raise SettlementVerificationError("invalid_decimals", "decimals must be an integer in [0, 36]")
    if isinstance(amount, bool) or not isinstance(amount, Decimal | str | int):
        raise SettlementVerificationError("invalid_amount", "amount must be a Decimal, a decimal string or an int")
    if isinstance(amount, str):
        if len(amount) > 96 or not _PLAIN_DECIMAL_RE.fullmatch(amount):
            raise SettlementVerificationError("invalid_amount", "amount must be a plain ASCII decimal string")
        try:
            value = Decimal(amount)
        except InvalidOperation as exc:
            raise SettlementVerificationError("invalid_amount", "amount is not a decimal number") from exc
    else:
        value = Decimal(amount)
    if not value.is_finite() or value <= 0:
        raise SettlementVerificationError("invalid_amount", "amount must be a finite positive number")
    if rounding not in ("exact", "up", "down"):
        raise SettlementVerificationError("invalid_rounding", "rounding must be 'exact', 'up' or 'down'")
    if value.adjusted() > 78:  # far above uint256 atomic units; refuse before any big-precision arithmetic
        raise SettlementVerificationError("invalid_amount", "amount exceeds uint256 atomic units")
    scale = Decimal(10) ** decimals
    quantum = Decimal(1).scaleb(-decimals)
    with localcontext() as context:
        context.prec = 120
        try:
            if rounding == "up":
                quantized = value.quantize(quantum, rounding=ROUND_CEILING)
            else:
                quantized = value.quantize(quantum, rounding=ROUND_FLOOR)
        except InvalidOperation as exc:
            raise SettlementVerificationError("invalid_amount", "amount cannot be represented") from exc
        if rounding == "exact" and quantized != value:
            raise SettlementVerificationError(
                "sub_atomic_precision", f"amount has more than {decimals} decimal places"
            )
        atomic = int(quantized * scale)
    if not 0 < atomic <= MAX_UINT256:
        raise SettlementVerificationError("invalid_amount", "amount is zero after rounding or exceeds uint256")
    return atomic


def usdc_decimal_to_atomic(amount: Decimal | str | int, *, rounding: Rounding = "exact") -> int:
    """A positive 6-decimal stablecoin amount (USDC / USDT) as integer atomic units, via ``Decimal`` only.

    ``rounding="exact"`` (default) refuses sub-atomic precision (e.g. ``"0.0000001"``); ``"up"`` / ``"down"``
    round to the 6th decimal (use ``"up"`` for an amount the merchant must receive in full).
    ``float``, ``bool``, NaN, infinities, zero, negatives and amounts above uint256 raise
    ``SettlementVerificationError("invalid_amount")``.
    """
    return decimal_to_atomic(amount, decimals=STABLECOIN_DECIMALS, rounding=rounding)


def atomic_to_usdc_decimal(amount_atomic: int) -> Decimal:
    """Integer atomic units back to an exact 6-decimal ``Decimal`` (display only)."""
    if isinstance(amount_atomic, bool) or not isinstance(amount_atomic, int) or amount_atomic < 0:
        raise SettlementVerificationError("invalid_amount", "amount_atomic must be a non-negative int")
    return (Decimal(amount_atomic) / _ATOMIC_SCALE).quantize(_QUANTUM)
