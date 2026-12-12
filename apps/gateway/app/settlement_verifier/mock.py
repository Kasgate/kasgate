"""Wave 4B (PR-4B-2): deterministic offline / TN10 destination verifier.

``MockDestinationVerifier`` implements ``DestinationVerifier`` over an in-memory registry of mock arrivals, so TN10
end-to-end runs and offline tests exercise the exact same protocol as the Base and Tron verifiers. It still enforces
the recipient, amount and confirmation checks; it never touches a network. It must never be wired for mainnet.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from app.settlement_verifier._common import MAX_UINT64, MAX_UINT256, SettlementVerificationError, strict_int
from app.settlement_verifier.interface import (
    DEFAULT_MIN_CONFIRMATIONS,
    MAX_CONFIRMATIONS,
    DestinationArrivalProof,
)

MOCK_RAIL: Final = "mock"
MOCK_TOKEN_CONTRACT: Final = "mock-usdc"  # noqa: S105 - a label, not a secret
_TX_HASH_RE: Final = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
_EVM_RE: Final = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _normalize_tx(value: object) -> str:
    if not isinstance(value, str) or not _TX_HASH_RE.fullmatch(value):
        raise SettlementVerificationError("invalid_tx_hash", "a mock tx hash is 64 hex characters (0x optional)")
    return value.lower()


def _normalize_recipient(value: object) -> str:
    """EVM-style addresses compare case-insensitively; anything else (e.g. Tron Base58) compares exactly."""
    if not isinstance(value, str) or not value or len(value) > 128 or value != value.strip():
        raise SettlementVerificationError("invalid_merchant_destination_address", "recipient must be a plain string")
    return value.lower() if _EVM_RE.fullmatch(value) else value


@dataclass(frozen=True, slots=True)
class MockArrival:
    """One registered mock transfer."""

    tx_hash: str
    recipient: str
    amount_atomic: int
    block_number: int
    confirmations: int
    token_contract: str = MOCK_TOKEN_CONTRACT
    succeeded: bool = True


class MockDestinationVerifier:
    """Deterministic in-memory ``DestinationVerifier`` (TN10 / offline only)."""

    def __init__(self, *, rail: str = MOCK_RAIL, token_contract: str = MOCK_TOKEN_CONTRACT) -> None:
        self._rail = rail
        self._token_contract = token_contract
        self._arrivals: dict[str, MockArrival] = {}

    @property
    def rail(self) -> str:
        return self._rail

    def register_arrival(
        self,
        *,
        tx_hash: str,
        recipient: str,
        amount_atomic: int,
        confirmations: int = DEFAULT_MIN_CONFIRMATIONS,
        block_number: int = 1,
        succeeded: bool = True,
    ) -> MockArrival:
        """Seed a mock transfer. Re-registering the same hash with different contents is refused (determinism)."""
        tx = _normalize_tx(tx_hash)
        arrival = MockArrival(
            tx_hash=tx,
            recipient=_normalize_recipient(recipient),
            amount_atomic=strict_int(amount_atomic, "amount_atomic", minimum=0, maximum=MAX_UINT256),
            block_number=strict_int(block_number, "block_number", maximum=MAX_UINT64),
            confirmations=strict_int(confirmations, "confirmations", maximum=MAX_UINT64),
            token_contract=self._token_contract,
            succeeded=bool(succeeded),
        )
        existing = self._arrivals.get(tx)
        if existing is not None and existing != arrival:
            raise SettlementVerificationError("duplicate_tx_hash", "this mock tx hash is already registered")
        self._arrivals[tx] = arrival
        return arrival

    async def verify_arrival(
        self,
        *,
        tx_hash: str,
        merchant_destination_address: str,
        expected_amount_atomic: int,
        min_confirmations: int = DEFAULT_MIN_CONFIRMATIONS,
    ) -> DestinationArrivalProof:
        tx = ""
        recipient = ""

        def fail(reason: str, arrival: MockArrival | None = None) -> DestinationArrivalProof:
            return DestinationArrivalProof(
                rail=self._rail,
                tx_hash=tx,
                token_contract=self._token_contract,
                recipient=recipient,
                amount_atomic=0 if arrival is None else arrival.amount_atomic,
                block_number=0 if arrival is None else arrival.block_number,
                confirmations=0 if arrival is None else arrival.confirmations,
                verified=False,
                failure_reason=reason,
            )

        try:
            tx = _normalize_tx(tx_hash)
            recipient = _normalize_recipient(merchant_destination_address)
            expected = strict_int(expected_amount_atomic, "expected_amount_atomic", minimum=1, maximum=MAX_UINT256)
            minimum = strict_int(min_confirmations, "min_confirmations", minimum=1, maximum=MAX_CONFIRMATIONS)
        except SettlementVerificationError as exc:
            return fail(exc.code)
        arrival = self._arrivals.get(tx)
        if arrival is None:
            return fail("tx_not_found")
        if not arrival.succeeded:
            return fail("tx_failed", arrival)
        if arrival.confirmations < minimum:
            return fail("insufficient_confirmations", arrival)
        if arrival.recipient != recipient:
            return fail("no_matching_transfer", None)
        if arrival.amount_atomic < expected:
            return fail("underpaid", arrival)
        return DestinationArrivalProof(
            rail=self._rail,
            tx_hash=tx,
            token_contract=self._token_contract,
            recipient=recipient,
            amount_atomic=arrival.amount_atomic,
            block_number=arrival.block_number,
            confirmations=arrival.confirmations,
            verified=True,
        )
