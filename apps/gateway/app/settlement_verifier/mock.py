"""Wave 4B (PR-4B-2): deterministic offline / TN10 destination verifier.

``MockDestinationVerifier`` implements ``DestinationVerifier`` over an in-memory registry of mock arrivals, so TN10
end-to-end runs and offline tests exercise the exact same protocol as the Base and Tron verifiers. It still enforces
the recipient, sender, amount, block and confirmation checks; it never touches a network.

It can never impersonate a real rail: it is flagged ``is_mock = True`` and refuses to be constructed with a
production rail name (``base_usdc``, ``tron_trc20_usdt``) or a production token contract (Base USDC, Tron USDT).
Transaction hashes are 64 hex characters with an optional ``0x`` prefix; both forms name the same transaction and
proofs carry the bare lowercase 64-hex form.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import ClassVar, Final

from app.settlement_verifier._common import MAX_UINT64, MAX_UINT256, SettlementVerificationError, strict_int
from app.settlement_verifier.evm_base import (
    BASE_USDC_CONTRACT,
    BASE_USDC_RAIL,
    BASE_USDT_CONTRACT,
    BASE_USDT_RAIL,
    BNB_USDT_CONTRACT,
    BNB_USDT_RAIL,
)
from app.settlement_verifier.interface import (
    DEFAULT_MIN_CONFIRMATIONS,
    MAX_CONFIRMATIONS,
    DestinationArrivalProof,
)
from app.settlement_verifier.solana_spl import SOLANA_USDT_MINT, SOLANA_USDT_RAIL
from app.settlement_verifier.tron_trc20 import TRON_USDT_CONTRACT, TRON_USDT_RAIL
from app.swap.addresses import base58_decode

MOCK_RAIL: Final = "mock"
MOCK_TOKEN_CONTRACT: Final = "mock-usdc"  # noqa: S105 - a label, not a secret
FORBIDDEN_RAILS: Final = frozenset({BASE_USDC_RAIL, BASE_USDT_RAIL, BNB_USDT_RAIL, SOLANA_USDT_RAIL, TRON_USDT_RAIL})
FORBIDDEN_TOKEN_CONTRACTS: Final = frozenset(
    {
        BASE_USDC_CONTRACT.lower(),
        BASE_USDT_CONTRACT.lower(),
        BNB_USDT_CONTRACT.lower(),
        SOLANA_USDT_MINT.lower(),
        TRON_USDT_CONTRACT.lower(),
    }
)
_TX_HASH_RE: Final = re.compile(r"^(?:0[xX])?([0-9a-fA-F]{64})$")
_EVM_RE: Final = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _normalize_tx(value: object) -> str:
    """64 lowercase hex characters (0x stripped) or a case-sensitive 64-byte Base58 Solana signature."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise SettlementVerificationError("invalid_tx_hash", "a mock tx hash must be 64 hex chars or 64-byte Base58")
    match = _TX_HASH_RE.fullmatch(value)
    if match is not None:
        return match.group(1).lower()
    if 64 <= len(value) <= 100:
        try:
            decoded = base58_decode(value)
        except ValueError:
            decoded = b""
        if len(decoded) == 64 and decoded != b"\x00" * 64:
            return value
    raise SettlementVerificationError(
        "invalid_tx_hash", "a mock tx hash is 64 hex characters (0x optional) or 64-byte Base58"
    )


def _normalize_address(value: object, field: str) -> str:
    """EVM-style addresses compare case-insensitively; anything else (e.g. Tron Base58) compares exactly."""
    if not isinstance(value, str) or not value or len(value) > 128 or value != value.strip():
        raise SettlementVerificationError(f"invalid_{field}", f"{field} must be a plain string")
    return value.lower() if _EVM_RE.fullmatch(value) else value


def _refuse_real_rail(rail: object, token_contract: object) -> None:
    if (
        not isinstance(rail, str)
        or not rail.strip()
        or not isinstance(token_contract, str)
        or not token_contract.strip()
    ):
        raise ValueError("MockDestinationVerifier needs a non-empty rail and token_contract")
    if rail.strip().lower() in FORBIDDEN_RAILS:
        raise ValueError(f"MockDestinationVerifier must never use the production rail {rail.strip()!r}")
    if token_contract.strip().lower() in FORBIDDEN_TOKEN_CONTRACTS:
        raise ValueError("MockDestinationVerifier must never use a production token contract")


@dataclass(frozen=True, slots=True)
class MockArrival:
    """One registered mock transfer (``sender`` is optional)."""

    tx_hash: str
    recipient: str
    amount_atomic: int
    block_number: int
    confirmations: int
    token_contract: str = MOCK_TOKEN_CONTRACT
    succeeded: bool = True
    sender: str | None = None


class MockDestinationVerifier:
    """Deterministic in-memory ``DestinationVerifier`` (TN10 / offline only; never a real rail)."""

    is_mock: ClassVar[bool] = True

    def __init__(self, *, rail: str = MOCK_RAIL, token_contract: str = MOCK_TOKEN_CONTRACT) -> None:
        _refuse_real_rail(rail, token_contract)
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
        sender: str | None = None,
    ) -> MockArrival:
        """Seed a mock transfer. Re-registering the same hash with different contents is refused (determinism)."""
        _refuse_real_rail(self._rail, self._token_contract)
        tx = _normalize_tx(tx_hash)
        arrival = MockArrival(
            tx_hash=tx,
            recipient=_normalize_address(recipient, "recipient"),
            amount_atomic=strict_int(amount_atomic, "amount_atomic", minimum=0, maximum=MAX_UINT256),
            block_number=strict_int(block_number, "block_number", maximum=MAX_UINT64),
            confirmations=strict_int(confirmations, "confirmations", maximum=MAX_UINT64),
            token_contract=self._token_contract,
            succeeded=bool(succeeded),
            sender=None if sender is None else _normalize_address(sender, "sender"),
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
        expected_sender: str | None = None,
        min_block_number: int | None = None,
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
            recipient = _normalize_address(merchant_destination_address, "merchant_destination_address")
            expected = strict_int(expected_amount_atomic, "expected_amount_atomic", minimum=1, maximum=MAX_UINT256)
            minimum = strict_int(min_confirmations, "min_confirmations", minimum=1, maximum=MAX_CONFIRMATIONS)
            sender = None if expected_sender is None else _normalize_address(expected_sender, "expected_sender")
            floor_block = (
                None
                if min_block_number is None
                else strict_int(min_block_number, "min_block_number", maximum=MAX_UINT64)
            )
        except SettlementVerificationError as exc:
            return fail(exc.code)
        arrival = self._arrivals.get(tx)
        if arrival is None:
            return fail("tx_not_found")
        if not arrival.succeeded:
            return fail("tx_failed", arrival)
        if floor_block is not None and arrival.block_number < floor_block:
            return fail("block_before_minimum", arrival)
        if arrival.confirmations < minimum:
            return fail("insufficient_confirmations", arrival)
        if arrival.recipient != recipient or (sender is not None and arrival.sender != sender):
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
