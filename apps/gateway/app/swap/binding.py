"""Binding of a swap provider's status reply to the stored settlement (fail closed on ANY mismatch).

A status reply (what the provider says about the order) is only ever accepted when every field it returns agrees
with what KasGate stored when the order was opened and the buyer's transaction was bound: the rail, the merchant
payout address and amount, the swap deposit address and amount and, once the buyer's txid is bound, the provider's
payin hash. A provider (or a spoofed reply) can therefore never finish a settlement for a different payout, a
different deposit or another buyer transaction.

The merchant payout hash is canonicalized per rail before it is verified or stored (Wave 4C): base:usdc as
"0x" + 64 lower-case hex, tron:usdt as bare 64 lower-case hex. "0x<hex>" and "<hex>" name the same transaction, so
storing either spelling as reported would let one payout slip past the (rail, payout hash) UNIQUE index and settle
a second order. A reply whose payout hash is not exactly 64 hex digits (after an optional 0x) is a mismatch.
"""

import re
from typing import Final

from app.models import StablecoinSettlement
from app.swap.addresses import base58_decode
from app.swap.types import StablecoinRail, SwapOrderResult
from app.swap.verifier import normalize_txid

_HEX64: Final = re.compile(r"[0-9a-fA-F]{64}")


class MalformedPayoutHashError(ValueError):
    """The provider's merchant payout hash is not a 64-hex-digit transaction hash."""


def canonical_payout_hash(rail: StablecoinRail | str, value: str) -> str:
    """The one stored / verified / signed spelling of a merchant payout hash on its rail.

    base:usdc / base:usdt / bnb:usdt -> "0x" + 64 lower-case hex; tron:usdt -> 64 lower-case hex (no prefix);
    solana:usdt ->
    canonical case-sensitive 64-byte Base58 transaction signature. Anything else raises MalformedPayoutHashError.
    """
    parsed = rail if isinstance(rail, StablecoinRail) else StablecoinRail(rail)
    if parsed is StablecoinRail.SOLANA_USDT:
        if not value or value != value.strip() or not (64 <= len(value) <= 100):
            raise MalformedPayoutHashError("the solana:usdt payout hash must be a 64-byte Base58 transaction signature")
        try:
            decoded = base58_decode(value)
        except ValueError as exc:
            raise MalformedPayoutHashError(f"invalid solana:usdt payout hash: {exc}") from None
        if len(decoded) != 64 or decoded == b"\x00" * 64:
            raise MalformedPayoutHashError("the solana:usdt payout hash must decode to a non-zero 64-byte signature")
        return value
    raw = value[2:] if value[:2] in ("0x", "0X") else value
    if _HEX64.fullmatch(raw) is None:
        raise MalformedPayoutHashError(f"the {parsed.value} payout hash must be 64 hex digits (optional 0x prefix)")
    raw = raw.lower()
    evm = parsed in (StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT, StablecoinRail.BNB_USDT)
    return "0x" + raw if evm else raw


def reported_payout_hash(row: StablecoinSettlement, result: SwapOrderResult) -> str | None:
    """The reply's merchant payout hash in canonical form for the settlement's rail (None when not reported yet).
    Raises MalformedPayoutHashError; provider_reply_mismatch reports that case as a mismatch first."""
    if result.merchant_stablecoin_tx_hash is None:
        return None
    return canonical_payout_hash(row.rail, result.merchant_stablecoin_tx_hash)


def _same_payout_address(rail: str, stored: str, reported: str) -> bool:
    """EVM hex addresses are case-insensitive (EIP-55 is only a checksum); Base58 (Solana / Tron) is exact."""
    if rail in (StablecoinRail.BASE_USDC.value, StablecoinRail.BASE_USDT.value, StablecoinRail.BNB_USDT.value):
        return stored.strip().lower() == reported.strip().lower()
    return stored.strip() == reported.strip()


def provider_reply_mismatch(row: StablecoinSettlement, result: SwapOrderResult) -> str | None:
    """The first disagreement between the provider's reply and the stored settlement (None: they agree)."""
    if result.rail.value != row.rail:
        return f"the provider reports rail {result.rail.value}, the settlement is {row.rail}"
    if not _same_payout_address(row.rail, row.merchant_payout_address, result.payout_address):
        return "the provider reports a different merchant payout address than the one stored"
    if result.expected_payout_amount < row.merchant_payout_usd:
        return (
            f"the provider's expected payout {result.expected_payout_amount} is below "
            f"the settlement's {row.merchant_payout_usd}"
        )
    if result.deposit_address.strip().lower() != row.swap_deposit_address.strip().lower():
        return "the provider reports a different swap deposit address than the one stored"
    if result.deposit_amount_sompi < row.swap_input_sompi:
        return (
            f"the provider's deposit amount {result.deposit_amount_sompi} sompi is below "
            f"the settlement's {row.swap_input_sompi} sompi"
        )
    reported = normalize_txid(result.swap_tx_hash)
    if reported is not None and row.buyer_kas_txid is not None and reported != normalize_txid(row.buyer_kas_txid):
        return "the provider's payin hash is not the buyer's bound Kaspa transaction"
    try:
        reported_payout_hash(row, result)
    except MalformedPayoutHashError as exc:
        return str(exc)
    return None
