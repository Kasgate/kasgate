"""Wave 4B (PR-4B-2): TRC20 USDT arrival verifier (Tron HTTP API / TronGrid, read-only).

Proof that Tron transaction ``tx_hash`` succeeded (``receipt.result == "SUCCESS"``) and its event logs contain
``Transfer(address,address,uint256)`` events FROM the exact USDT contract TO the merchant worth at least
``expected_amount_atomic`` (6 decimals), with ``now_block - block + 1 >= min_confirmations``.

By default both calls go to the SOLIDITY node (``/walletsolidity/gettransactioninfobyid``,
``/walletsolidity/getnowblock``), which only knows irreversible (solidified) blocks; an unknown or not yet solidified
transaction comes back as ``{}`` and fails closed as ``tx_not_found``.

Tron log addresses are 20-byte hex (no ``41`` version byte); both that and the ``41``-prefixed form are accepted and
compared to the Base58Check-decoded contract. Topics and data are hex words without ``0x`` (an ``0x`` prefix is
tolerated). Transport is injectable (``TronHttpTransport``), so tests never touch the network.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Final, Protocol, runtime_checkable

import httpx

from app.settlement_verifier._common import (
    MAX_UINT64,
    MAX_UINT256,
    TRANSFER_TOPIC0_HEX,
    SettlementVerificationError,
    address_from_topic,
    strict_int,
    tron_address_hex,
    tron_log_address_hex,
    word256,
)
from app.settlement_verifier.interface import (
    DEFAULT_MIN_CONFIRMATIONS,
    MAX_CONFIRMATIONS,
    DestinationArrivalProof,
)

TRON_USDT_CONTRACT: Final = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRON_USDT_DECIMALS: Final = 6
TRON_USDT_RAIL: Final = "tron_trc20_usdt"
TRONGRID_API_BASE: Final = "https://api.trongrid.io"
TX_INFO_PATH: Final = "/walletsolidity/gettransactioninfobyid"
NOW_BLOCK_PATH: Final = "/walletsolidity/getnowblock"
DEFAULT_TIMEOUT_S: Final = 15.0

_TXID_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")


@runtime_checkable
class TronHttpTransport(Protocol):
    """One Tron HTTP API POST: return the decoded JSON body, raise on transport trouble."""

    async def post(self, path: str, body: dict[str, Any]) -> Any: ...


class HttpxTronTransport:
    """``TronHttpTransport`` over an injectable ``httpx.AsyncClient`` (optional TronGrid API key header)."""

    def __init__(
        self,
        base_url: str = TRONGRID_API_BASE,
        *,
        client: httpx.AsyncClient | None = None,
        api_key: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.startswith(("https://", "http://")):
            raise SettlementVerificationError("invalid_rpc_url", "base_url must be http(s)")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 120:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 120]")
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._headers = {"TRON-PRO-API-KEY": api_key} if api_key else {}
        self._timeout = float(timeout_s)

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        url = f"{self._base_url}{path}"
        try:
            if self._client is not None:
                response = await self._client.post(url, json=body, headers=self._headers, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(url, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            raise SettlementVerificationError("rpc_unavailable", f"Tron API request failed: {exc}") from exc
        if response.status_code != 200:
            raise SettlementVerificationError("rpc_unavailable", f"Tron API answered HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise SettlementVerificationError("malformed_reply", "Tron API reply is not JSON") from exc


def _now_block_number(reply: object) -> int:
    header = reply.get("block_header") if isinstance(reply, dict) else None
    raw = header.get("raw_data") if isinstance(header, dict) else None
    number = raw.get("number") if isinstance(raw, dict) else None
    if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= MAX_UINT64:
        raise SettlementVerificationError("malformed_reply", "Tron now-block has no valid number")
    return number


def sum_tron_transfer_logs(logs: object, *, token_hex: str, recipient_hex: str) -> tuple[int, int]:
    """(total value, matching log count) of clean USDT ``Transfer`` logs to ``recipient_hex`` in a Tron tx info."""
    if logs is None:
        return 0, 0
    if not isinstance(logs, list):
        raise SettlementVerificationError("malformed_reply", "Tron logs are not a list")
    total = 0
    matches = 0
    for log in logs:
        if not isinstance(log, dict):
            raise SettlementVerificationError("malformed_reply", "a Tron log is not an object")
        if tron_log_address_hex(log.get("address")) != token_hex:
            continue  # another contract (including a spoofed look-alike token): never counts
        topics = log.get("topics")
        if not isinstance(topics, list) or not topics:
            raise SettlementVerificationError("malformed_reply", "a token log has no topics")
        if word256(topics[0], "topics[0]", allow_0x=True) != TRANSFER_TOPIC0_HEX:
            continue
        if len(topics) != 3:
            continue
        to_hex = address_from_topic(word256(topics[2], "topics[2]", allow_0x=True))
        if to_hex is None or to_hex != recipient_hex:
            continue
        value = int(word256(log.get("data"), "data", allow_0x=True), 16)
        if not 0 <= value <= MAX_UINT256:  # pragma: no cover - a 64-hex word is always in range
            raise SettlementVerificationError("malformed_reply", "transfer value out of range")
        total += value
        matches += 1
    return total, matches


class TronUsdtVerifier:
    """``DestinationVerifier`` for USDT on TRC20 (read-only). Never raises from ``verify_arrival``."""

    def __init__(
        self,
        transport: TronHttpTransport,
        *,
        token_contract: str = TRON_USDT_CONTRACT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        tx_info_path: str = TX_INFO_PATH,
        now_block_path: str = NOW_BLOCK_PATH,
        rail: str = TRON_USDT_RAIL,
    ) -> None:
        if not isinstance(transport, TronHttpTransport):
            raise SettlementVerificationError("invalid_transport", "transport must implement TronHttpTransport")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 300:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 300]")
        self._transport = transport
        self._token_hex = tron_address_hex(token_contract, "token_contract")
        self._token_display = token_contract
        self._timeout = float(timeout_s)
        self._tx_info_path = tx_info_path
        self._now_block_path = now_block_path
        self._rail = rail

    @property
    def rail(self) -> str:
        return self._rail

    @property
    def token_contract(self) -> str:
        return self._token_display

    @property
    def token_contract_hex(self) -> str:
        """The contract's 20-byte body as 40 lowercase hex (without the ``41`` version byte)."""
        return self._token_hex

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        return await asyncio.wait_for(self._transport.post(path, body), timeout=self._timeout)

    async def verify_arrival(
        self,
        *,
        tx_hash: str,
        merchant_destination_address: str,
        expected_amount_atomic: int,
        min_confirmations: int = DEFAULT_MIN_CONFIRMATIONS,
    ) -> DestinationArrivalProof:
        tx = tx_hash.lower() if isinstance(tx_hash, str) and _TXID_RE.fullmatch(tx_hash) else ""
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
            recipient_hex = tron_address_hex(merchant_destination_address, "merchant_destination_address")
            recipient = merchant_destination_address
            expected = strict_int(expected_amount_atomic, "expected_amount_atomic", minimum=1, maximum=MAX_UINT256)
            minimum = strict_int(min_confirmations, "min_confirmations", minimum=1, maximum=MAX_CONFIRMATIONS)
        except SettlementVerificationError as exc:
            return fail(exc.code)

        try:
            info = await self._post(self._tx_info_path, {"value": tx})
            if not isinstance(info, dict):
                return fail("malformed_reply")
            if not info:
                return fail("tx_not_found")
            reported = info.get("id")
            if not isinstance(reported, str) or reported.lower() != tx:
                return fail("tx_hash_mismatch")
            receipt = info.get("receipt")
            result = receipt.get("result") if isinstance(receipt, dict) else None
            if result != "SUCCESS":
                return fail("tx_failed" if isinstance(result, str) else "missing_receipt_result")
            if info.get("result") not in (None, "SUCCESS"):
                return fail("tx_failed")
            block = strict_int(info.get("blockNumber"), "blockNumber")
            now_block = _now_block_number(await self._post(self._now_block_path, {}))
            if now_block < block:
                return fail("block_ahead_of_head")
            confirmations = now_block - block + 1
            amount, matches = sum_tron_transfer_logs(
                info.get("log"), token_hex=self._token_hex, recipient_hex=recipient_hex
            )
        except TimeoutError:
            return fail("rpc_timeout")
        except SettlementVerificationError as exc:
            return fail("malformed_reply" if exc.code == "invalid_blockNumber" else exc.code)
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
