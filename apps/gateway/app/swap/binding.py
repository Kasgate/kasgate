"""Binding of a swap provider's status reply to the stored settlement (fail closed on ANY mismatch).

A status reply (what the provider says about the order) is only ever accepted when every field it returns agrees
with what KasGate stored when the order was opened and the buyer's transaction was bound: the rail, the merchant
payout address and amount, the swap deposit address and amount and, once the buyer's txid is bound, the provider's
payin hash. A provider (or a spoofed reply) can therefore never finish a settlement for a different payout, a
different deposit or another buyer transaction.
"""

from app.models import StablecoinSettlement
from app.swap.types import StablecoinRail, SwapOrderResult
from app.swap.verifier import normalize_txid


def _same_payout_address(rail: str, stored: str, reported: str) -> bool:
    """EVM hex addresses are case-insensitive (EIP-55 is only a checksum); Tron Base58Check is exact."""
    if rail == StablecoinRail.BASE_USDC.value:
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
    return None
