"""Solana SPL USDT arrival verifier (Solana JSON-RPC, read-only).

Proof that ``tx_hash`` (a 64-byte Base58 transaction signature) finalized on Solana with ``meta.err is None`` and
increased the merchant's SPL USDT token balance (mint ``Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB``, 6 decimals)
by at least ``expected_amount_atomic`` atomic units.

Read-only and fail closed throughout: uses ``getTransaction`` with ``encoding="jsonParsed"``,
``maxSupportedTransactionVersion=0``, ``commitment="finalized"``, and ``getSlot`` with ``commitment="finalized"``.
Transport is injectable (``JsonRpcTransport``), so tests never touch the network.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from app.settlement_verifier._common import MAX_UINT256, SettlementVerificationError, strict_int
from app.settlement_verifier.evm_base import DEFAULT_TIMEOUT_S, JsonRpcTransport
from app.settlement_verifier.interface import (
    MAX_CONFIRMATIONS,
    DestinationArrivalProof,
)
from app.swap.addresses import base58_decode

SOLANA_USDT_MINT: Final = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
SOLANA_USDT_DECIMALS: Final = 6
SOLANA_USDT_RAIL: Final = "solana_spl_usdt"
DEFAULT_SOLANA_MIN_CONFIRMATIONS: Final = 1


def _validate_solana_pubkey(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or not (32 <= len(value) <= 44):
        raise SettlementVerificationError(f"invalid_{field}", f"{field} must be a 32-byte Base58 Solana public key")
    try:
        raw = base58_decode(value)
    except ValueError as exc:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} is not valid Base58: {exc}") from None
    if len(raw) != 32 or raw == b"\x00" * 32:
        raise SettlementVerificationError(f"invalid_{field}", f"{field} must decode to a non-zero 32-byte public key")
    return value


def _validate_solana_signature(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or not (64 <= len(value) <= 100):
        raise SettlementVerificationError("invalid_tx_hash", "tx_hash must be a 64-byte Base58 Solana signature")
    try:
        raw = base58_decode(value)
    except ValueError as exc:
        raise SettlementVerificationError("invalid_tx_hash", f"tx_hash is not valid Base58: {exc}") from None
    if len(raw) != 64 or raw == b"\x00" * 64:
        raise SettlementVerificationError("invalid_tx_hash", "tx_hash must decode to a non-zero 64-byte signature")
    return value


def _parse_token_amount(entry: dict[str, Any]) -> int:
    ui = entry.get("uiTokenAmount")
    if not isinstance(ui, dict):
        raise SettlementVerificationError("malformed_reply", "token balance entry missing uiTokenAmount")
    raw_amount = ui.get("amount")
    if not isinstance(raw_amount, str) or not raw_amount.isdigit():
        raise SettlementVerificationError("malformed_reply", "token balance uiTokenAmount.amount is not an integer")
    amount = int(raw_amount)
    if amount > MAX_UINT256:
        raise SettlementVerificationError("malformed_reply", "token balance exceeds uint256")
    return amount


def _token_balances_by_owner(
    meta: dict[str, Any], *, token_mint: str
) -> tuple[dict[int, tuple[str | None, int]], dict[int, tuple[str | None, int]]]:
    """Index ``preTokenBalances`` / ``postTokenBalances`` of ``token_mint`` by ``accountIndex`` -> (owner, amount)."""
    pre_list = meta.get("preTokenBalances")
    post_list = meta.get("postTokenBalances")
    if pre_list is None:
        pre_list = []
    if post_list is None:
        post_list = []
    if not isinstance(pre_list, list) or not isinstance(post_list, list):
        raise SettlementVerificationError("malformed_reply", "preTokenBalances / postTokenBalances must be lists")

    def _index(entries: list[Any]) -> dict[int, tuple[str | None, int]]:
        out: dict[int, tuple[str | None, int]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise SettlementVerificationError("malformed_reply", "token balance entry must be an object")
            if entry.get("mint") != token_mint:
                continue
            idx = entry.get("accountIndex")
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                raise SettlementVerificationError(
                    "malformed_reply", "token balance accountIndex must be a non-negative int"
                )
            owner = entry.get("owner")
            out[idx] = (owner if isinstance(owner, str) else None, _parse_token_amount(entry))
        return out

    return _index(pre_list), _index(post_list)


def _owner_deltas(
    pre: dict[int, tuple[str | None, int]], post: dict[int, tuple[str | None, int]], owner: str
) -> tuple[int, int]:
    """Return (net ``post - pre`` delta, touched account count) over every token account of ``owner``.

    An account counts for ``owner`` when either its pre or post entry names ``owner`` (a closed account is
    missing from post, a newly created one from pre). Negative deltas (outflows) are included, so moving
    tokens between the owner's own accounts nets to zero.
    """
    total = 0
    touched = 0
    for idx in sorted(set(pre) | set(post)):
        pre_entry = pre.get(idx)
        post_entry = post.get(idx)
        owners = {e[0] for e in (pre_entry, post_entry) if e is not None}
        if owner not in owners:
            continue
        touched += 1
        total += (post_entry[1] if post_entry is not None else 0) - (pre_entry[1] if pre_entry is not None else 0)
    if abs(total) > MAX_UINT256:
        raise SettlementVerificationError("malformed_reply", "net token delta exceeds uint256")
    return total, touched


def sum_solana_token_deltas(
    meta: dict[str, Any],
    *,
    account_keys: list[str],
    token_mint: str,
    recipient: str,
) -> tuple[int, int]:
    """Return (net atomic delta, touched account count) for ``token_mint`` across every account owned by ``recipient``.

    ``account_keys`` is kept for call compatibility; ownership is decided by the balance entries' ``owner`` field.
    """
    del account_keys
    pre, post = _token_balances_by_owner(meta, token_mint=token_mint)
    return _owner_deltas(pre, post, recipient)


class SolanaUsdtVerifier:
    """``DestinationVerifier`` for SPL USDT on Solana (read-only JSON-RPC). Never raises from ``verify_arrival``."""

    def __init__(
        self,
        transport: JsonRpcTransport,
        *,
        token_mint: str = SOLANA_USDT_MINT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        rail: str = SOLANA_USDT_RAIL,
    ) -> None:
        if not isinstance(transport, JsonRpcTransport):
            raise SettlementVerificationError("invalid_transport", "transport must implement JsonRpcTransport")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 300:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 300]")
        self._transport = transport
        self._token_mint = _validate_solana_pubkey(token_mint, "token_contract")
        self._timeout = float(timeout_s)
        self._rail = rail

    @property
    def rail(self) -> str:
        return self._rail

    @property
    def token_contract(self) -> str:
        return self._token_mint

    async def _call(self, method: str, params: list[Any]) -> Any:
        return await asyncio.wait_for(self._transport.call(method, params), timeout=self._timeout)

    async def verify_arrival(
        self,
        *,
        tx_hash: str,
        merchant_destination_address: str,
        expected_amount_atomic: int,
        min_confirmations: int = DEFAULT_SOLANA_MIN_CONFIRMATIONS,
        expected_sender: str | None = None,
        min_block_number: int | None = None,
    ) -> DestinationArrivalProof:
        tx = ""
        recipient = ""
        sender: str | None = None
        amount = 0
        slot = 0
        confirmations = 0

        def fail(reason: str) -> DestinationArrivalProof:
            return DestinationArrivalProof(
                rail=self._rail,
                tx_hash=tx,
                token_contract=self._token_mint,
                recipient=recipient,
                amount_atomic=amount,
                block_number=slot,
                confirmations=confirmations,
                verified=False,
                failure_reason=reason,
            )

        try:
            tx = _validate_solana_signature(tx_hash)
            recipient = _validate_solana_pubkey(merchant_destination_address, "recipient")
            expected = strict_int(expected_amount_atomic, "expected_amount", minimum=1, maximum=MAX_UINT256)
            minimum = strict_int(min_confirmations, "min_confirmations", minimum=1, maximum=MAX_CONFIRMATIONS)
            floor_slot = (
                None
                if min_block_number is None
                else strict_int(min_block_number, "min_block_number", minimum=0, maximum=MAX_UINT256)
            )
            sender = None if expected_sender is None else _validate_solana_pubkey(expected_sender, "expected_sender")
        except SettlementVerificationError as exc:
            return fail(exc.code)

        try:
            reply = await self._call(
                "getTransaction",
                [tx, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "finalized"}],
            )
            if reply is None:
                return fail("tx_not_found")
            if not isinstance(reply, dict):
                return fail("malformed_reply")
            meta = reply.get("meta")
            if not isinstance(meta, dict):
                return fail("malformed_reply")
            if "err" not in meta:
                # A finalized transaction's meta always carries "err" (null on success); a missing key is malformed.
                return fail("malformed_reply")
            if meta["err"] is not None:
                return fail("tx_reverted")
            raw_slot = reply.get("slot")
            if isinstance(raw_slot, bool) or not isinstance(raw_slot, int) or raw_slot < 0:
                return fail("malformed_reply")
            slot = raw_slot
            if floor_slot is not None and slot < floor_slot:
                return fail("block_before_minimum")
            raw_latest = await self._call("getSlot", [{"commitment": "finalized"}])
            if isinstance(raw_latest, bool) or not isinstance(raw_latest, int) or raw_latest < 0:
                return fail("malformed_reply")
            if raw_latest < slot:
                return fail("block_ahead_of_head")
            confirmations = raw_latest - slot + 1
            pre_balances, post_balances = _token_balances_by_owner(meta, token_mint=self._token_mint)
            net, matches = _owner_deltas(pre_balances, post_balances, recipient)
            amount = max(net, 0)
            sender_delta = 0 if sender is None else _owner_deltas(pre_balances, post_balances, sender)[0]
        except TimeoutError:
            return fail("rpc_timeout")
        except SettlementVerificationError as exc:
            return fail(exc.code)
        except Exception:
            return fail("rpc_unavailable")

        if confirmations < minimum:
            return fail("insufficient_confirmations")
        if matches == 0:
            return fail("no_matching_transfer")
        if sender is not None and sender_delta >= 0:
            # expected_sender must be the source: its own token accounts of this mint must show a net decrease.
            return fail("no_matching_transfer")
        if amount < expected:
            return fail("underpaid")
        return DestinationArrivalProof(
            rail=self._rail,
            tx_hash=tx,
            token_contract=self._token_mint,
            recipient=recipient,
            amount_atomic=amount,
            block_number=slot,
            confirmations=confirmations,
            verified=True,
        )
