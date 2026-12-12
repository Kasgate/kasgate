"""Wave 4B (PR-4B-2): Base USDC arrival verifier (EVM JSON-RPC, read-only).

Proof that ``tx_hash`` on Base emitted ``Transfer(address,address,uint256)`` events FROM the exact USDC contract TO the
merchant's address worth at least ``expected_amount_atomic`` (6 decimals), in a successful (``status == 0x1``) receipt
with at least ``min_confirmations`` blocks on top (``latest - block + 1``).

Red-team rules: logs flagged ``removed`` (re-org) never count; only logs whose ``address`` equals the token contract
count (a fake ERC-20 emitting a look-alike ``Transfer`` is ignored); the recipient topic must be a clean ABI address
word (top 12 bytes zero); ``data`` must be exactly one uint256 word. Transport is injectable (``JsonRpcTransport``),
so tests never touch the network.
"""

from __future__ import annotations

import asyncio
import itertools
import re
from typing import Any, Final, Protocol, runtime_checkable

import httpx

from app.pay_addresses import eip55_checksum
from app.settlement_verifier._common import (
    ERC20_TRANSFER_TOPIC0,
    MAX_UINT256,
    SettlementVerificationError,
    address_from_topic,
    evm_address_hex,
    hex_quantity,
    strict_int,
    word256,
)
from app.settlement_verifier.interface import (
    DEFAULT_MIN_CONFIRMATIONS,
    MAX_CONFIRMATIONS,
    DestinationArrivalProof,
)

BASE_USDC_CONTRACT: Final = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_USDC_DECIMALS: Final = 6
BASE_CHAIN_ID: Final = 8453
BASE_USDC_RAIL: Final = "base_usdc"
DEFAULT_TIMEOUT_S: Final = 15.0

_TX_HASH_RE: Final = re.compile(r"^0x[0-9a-fA-F]{64}$")


@runtime_checkable
class JsonRpcTransport(Protocol):
    """One JSON-RPC 2.0 call: return the ``result`` member, raise on transport or JSON-RPC error."""

    async def call(self, method: str, params: list[Any]) -> Any: ...


class HttpxJsonRpcTransport:
    """``JsonRpcTransport`` over HTTP POST (injectable ``httpx.AsyncClient``); checks ``jsonrpc``, ``id``, ``error``."""

    def __init__(self, url: str, *, client: httpx.AsyncClient | None = None, timeout_s: float = DEFAULT_TIMEOUT_S):
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise SettlementVerificationError("invalid_rpc_url", "rpc url must be http(s)")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 120:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 120]")
        self._url = url
        self._client = client
        self._timeout = float(timeout_s)
        self._ids = itertools.count(1)

    async def call(self, method: str, params: list[Any]) -> Any:
        request_id = next(self._ids)
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            if self._client is not None:
                response = await self._client.post(self._url, json=payload, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(self._url, json=payload)
        except httpx.HTTPError as exc:
            raise SettlementVerificationError("rpc_unavailable", f"{method} request failed: {exc}") from exc
        if response.status_code != 200:
            raise SettlementVerificationError("rpc_unavailable", f"{method} answered HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise SettlementVerificationError("malformed_reply", f"{method} reply is not JSON") from exc
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
            raise SettlementVerificationError("malformed_reply", f"{method} reply is not a JSON-RPC 2.0 object")
        reply_id = body.get("id")
        if isinstance(reply_id, bool) or reply_id != request_id:
            raise SettlementVerificationError("malformed_reply", f"{method} reply id does not match the request")
        if body.get("error") is not None:
            raise SettlementVerificationError("rpc_error", f"{method} returned a JSON-RPC error")
        if "result" not in body:
            raise SettlementVerificationError("malformed_reply", f"{method} reply has no result")
        return body["result"]


def sum_evm_transfer_logs(logs: object, *, token_hex: str, recipient_hex: str) -> tuple[int, int]:
    """(total value, matching log count) of clean USDC ``Transfer`` logs to ``recipient_hex`` in a receipt.

    Raises ``SettlementVerificationError("malformed_reply")`` for a malformed log list or a malformed log emitted by
    the token contract itself; logs of other contracts are skipped without being parsed (they cannot count).
    """
    if not isinstance(logs, list):
        raise SettlementVerificationError("malformed_reply", "receipt logs are not a list")
    total = 0
    matches = 0
    for log in logs:
        if not isinstance(log, dict):
            raise SettlementVerificationError("malformed_reply", "a receipt log is not an object")
        removed = log.get("removed", False)
        if removed is True:
            continue
        if removed is not False:
            raise SettlementVerificationError("malformed_reply", "a receipt log has a malformed removed flag")
        address = log.get("address")
        if not isinstance(address, str) or address.lower() != "0x" + token_hex:
            continue
        topics = log.get("topics")
        if not isinstance(topics, list) or not topics:
            raise SettlementVerificationError("malformed_reply", "a token log has no topics")
        if not isinstance(topics[0], str) or topics[0].lower() != ERC20_TRANSFER_TOPIC0:
            continue  # Approval or another event of the token
        if len(topics) != 3:
            continue  # not the ERC-20 Transfer shape (e.g. ERC-721 style with an indexed value)
        to_word = _topic(topics[2])
        to_hex = address_from_topic(to_word)
        if to_hex is None or to_hex != recipient_hex:
            continue
        data = log.get("data")
        value = int(_topic(data), 16)
        if not 0 <= value <= MAX_UINT256:  # pragma: no cover - a 64-hex word is always in range
            raise SettlementVerificationError("malformed_reply", "transfer value out of range")
        total += value
        matches += 1
    return total, matches


def _topic(value: object) -> str:
    """A ``0x``-prefixed 32-byte EVM word as 64 lowercase hex (strict: the prefix is required)."""
    if not isinstance(value, str) or value[:2] != "0x":
        raise SettlementVerificationError("malformed_reply", "an EVM log word must be 0x + 64 hex")
    return word256(value[2:], "log word", allow_0x=False)


class BaseUsdcVerifier:
    """``DestinationVerifier`` for USDC on Base (read-only JSON-RPC). Never raises from ``verify_arrival``."""

    def __init__(
        self,
        transport: JsonRpcTransport,
        *,
        token_contract: str = BASE_USDC_CONTRACT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        rail: str = BASE_USDC_RAIL,
    ) -> None:
        if not isinstance(transport, JsonRpcTransport):
            raise SettlementVerificationError("invalid_transport", "transport must implement JsonRpcTransport")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 300:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 300]")
        self._transport = transport
        self._token_hex = evm_address_hex(token_contract, "token_contract")
        self._token_display = "0x" + eip55_checksum(self._token_hex)
        self._timeout = float(timeout_s)
        self._rail = rail

    @property
    def rail(self) -> str:
        return self._rail

    @property
    def token_contract(self) -> str:
        return self._token_display

    async def _call(self, method: str, params: list[Any]) -> Any:
        return await asyncio.wait_for(self._transport.call(method, params), timeout=self._timeout)

    async def verify_arrival(
        self,
        *,
        tx_hash: str,
        merchant_destination_address: str,
        expected_amount_atomic: int,
        min_confirmations: int = DEFAULT_MIN_CONFIRMATIONS,
    ) -> DestinationArrivalProof:
        tx = tx_hash.lower() if isinstance(tx_hash, str) and _TX_HASH_RE.fullmatch(tx_hash) else ""
        recipient = ""
        amount = 0
        block = 0
        confirmations = 0

        def fail(reason: str) -> DestinationArrivalProof:
            return DestinationArrivalProof(
                rail=self._rail,
                tx_hash=tx,
                token_contract=self._token_display,
                recipient=recipient,
                amount_atomic=amount,
                block_number=block,
                confirmations=confirmations,
                verified=False,
                failure_reason=reason,
            )

        if not tx:
            return fail("invalid_tx_hash")
        try:
            recipient_hex = evm_address_hex(merchant_destination_address, "merchant_destination_address")
            recipient = "0x" + eip55_checksum(recipient_hex)
            expected = strict_int(expected_amount_atomic, "expected_amount_atomic", minimum=1, maximum=MAX_UINT256)
            minimum = strict_int(min_confirmations, "min_confirmations", minimum=1, maximum=MAX_CONFIRMATIONS)
        except SettlementVerificationError as exc:
            return fail(exc.code)

        try:
            receipt = await self._call("eth_getTransactionReceipt", [tx])
            if receipt is None:
                return fail("tx_not_found")
            if not isinstance(receipt, dict):
                return fail("malformed_reply")
            reported = receipt.get("transactionHash")
            if not isinstance(reported, str) or reported.lower() != tx:
                return fail("tx_hash_mismatch")
            status = receipt.get("status")
            if status != "0x1":
                return fail("tx_reverted" if status == "0x0" else "malformed_status")
            block = hex_quantity(receipt.get("blockNumber"), "blockNumber")
            latest = hex_quantity(await self._call("eth_blockNumber", []), "eth_blockNumber")
            if latest < block:
                return fail("block_ahead_of_head")
            confirmations = latest - block + 1
            amount, matches = sum_evm_transfer_logs(
                receipt.get("logs"), token_hex=self._token_hex, recipient_hex=recipient_hex
            )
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
        if amount < expected:
            return fail("underpaid")
        return DestinationArrivalProof(
            rail=self._rail,
            tx_hash=tx,
            token_contract=self._token_display,
            recipient=recipient,
            amount_atomic=amount,
            block_number=block,
            confirmations=confirmations,
            verified=True,
        )
