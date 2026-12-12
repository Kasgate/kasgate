"""Verification of the buyer's single atomic 2-output Kaspa L1 transaction (read-only; nothing is submitted).

Output 2 (the protocol fee) must be an accepted output of `tx_id` paying the treasury EXACTLY `protocol_fee_sompi`.
Output 1 (the swap input) must be an output of `tx_id` paying the provider's deposit address EXACTLY
`swap_input_sompi`; when the provider has already swept its deposit (the UTXO is spent), the provider's own order
status (deposit confirmed) stands in for it. Raises `PaymentVerificationError` (`payment_not_found`,
`invalid_payment`) or `RpcUnavailableError`.
"""

from typing import Any, Protocol

from app.payments import PaymentVerificationError, RpcUnavailableError


class UtxoSource(Protocol):
    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]: ...


class BuyerTxVerifier(Protocol):
    async def verify(
        self,
        *,
        tx_id: str,
        deposit_address: str,
        swap_input_sompi: int,
        treasury_address: str,
        protocol_fee_sompi: int,
        deposit_confirmed_by_provider: bool,
    ) -> None: ...


def _amounts_of(entries: list[dict[str, Any]], tx_id: str) -> list[int]:
    amounts: list[int] = []
    for entry in entries:
        outpoint = entry.get("outpoint")
        utxo = entry.get("utxoEntry")
        if not isinstance(outpoint, dict) or not isinstance(utxo, dict):
            continue
        entry_tx = outpoint.get("transactionId")
        amount = utxo.get("amount")
        if isinstance(entry_tx, str) and entry_tx.lower() == tx_id:
            if isinstance(amount, bool) or not isinstance(amount, int):
                raise PaymentVerificationError("invalid_payment", f"a UTXO of {tx_id} is malformed in the node reply")
            amounts.append(amount)
    return amounts


class NodeBuyerTxVerifier:
    """Checks the two outputs against the node's UTXO index (`KaspaEngine.utxos_for_address`)."""

    def __init__(self, source: UtxoSource) -> None:
        self._source = source

    async def _amounts(self, address: str, tx_id: str) -> list[int]:
        try:
            return _amounts_of(await self._source.utxos_for_address(address), tx_id)
        except PaymentVerificationError:
            raise
        except Exception as exc:
            raise RpcUnavailableError(f"node UTXO lookup failed: {type(exc).__name__}") from None

    async def verify(
        self,
        *,
        tx_id: str,
        deposit_address: str,
        swap_input_sompi: int,
        treasury_address: str,
        protocol_fee_sompi: int,
        deposit_confirmed_by_provider: bool,
    ) -> None:
        fee_outputs = await self._amounts(treasury_address, tx_id)
        if not fee_outputs:
            raise PaymentVerificationError(
                "payment_not_found", f"{tx_id} has no accepted output to the KasGate treasury yet; retry shortly"
            )
        if protocol_fee_sompi not in fee_outputs:
            raise PaymentVerificationError(
                "invalid_payment", f"{tx_id} does not pay the treasury exactly {protocol_fee_sompi} sompi"
            )
        deposit_outputs = await self._amounts(deposit_address, tx_id)
        if deposit_outputs:
            if swap_input_sompi not in deposit_outputs:
                raise PaymentVerificationError(
                    "invalid_payment", f"{tx_id} does not pay the swap deposit exactly {swap_input_sompi} sompi"
                )
            return
        if not deposit_confirmed_by_provider:
            raise PaymentVerificationError(
                "payment_not_found", f"{tx_id} has no visible output to the swap deposit address yet; retry shortly"
            )
