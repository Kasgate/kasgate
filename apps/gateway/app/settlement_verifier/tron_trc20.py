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
    capped_http_json,
    strict_int,
    tron_address_hex,
    tron_log_address_hex,
    validate_endpoint_url,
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
GENESIS_BLOCK_PATH: Final = "/walletsolidity/getblockbynum"
# Tron mainnet's block 0 id (the network fingerprint); pass it as ``expected_genesis_block_id`` to pin the network.
TRON_MAINNET_GENESIS_BLOCK_ID: Final = "00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc"
SOLIDITY_PATH_PREFIX: Final = "/walletsolidity/"
DEFAULT_TIMEOUT_S: Final = 15.0

_TXID_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_PATH_RE: Final = re.compile(r"^/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*$")
_API_KEY_RE: Final = re.compile(r"^[A-Za-z0-9._~+/=-]{1,256}$")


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
        self._base_url = validate_endpoint_url(base_url, allow_query=False).rstrip("/")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 120:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 120]")
        if api_key is not None and (not isinstance(api_key, str) or not _API_KEY_RE.fullmatch(api_key)):
            raise SettlementVerificationError("invalid_api_key", "api_key must be a short header-safe string")
        self._client = client
        # validate_endpoint_url only admits cleartext http for loopback hosts, so the key never leaves the machine
        # unencrypted.
        self._headers = {"TRON-PRO-API-KEY": api_key} if api_key else {}
        self._timeout = float(timeout_s)

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        _, reply = await capped_http_json(
            "POST",
            f"{self._base_url}{path}",
            client=self._client,
            timeout_s=self._timeout,
            label="Tron API",
            unavailable_code="rpc_unavailable",
            json_body=body,
            headers=self._headers,
        )
        return reply


def _now_block_number(reply: object) -> int:
    header = reply.get("block_header") if isinstance(reply, dict) else None
    raw = header.get("raw_data") if isinstance(header, dict) else None
    number = raw.get("number") if isinstance(raw, dict) else None
    if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= MAX_UINT64:
        raise SettlementVerificationError("malformed_reply", "Tron now-block has no valid number")
    return number


def sum_tron_transfer_logs(
    logs: object, *, token_hex: str, recipient_hex: str, sender_hex: str | None = None
) -> tuple[int, int]:
    """(total value, matching log count) of clean USDT ``Transfer`` logs to ``recipient_hex`` in a Tron tx info.

    With ``sender_hex`` only transfers whose ``from`` topic (``topics[1]``, a clean address word) equals it count.
    """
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
        if sender_hex is not None:
            from_hex = address_from_topic(word256(topics[1], "topics[1]", allow_0x=True))
            if from_hex is None or from_hex != sender_hex:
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
        allow_unsolidified: bool = False,
        expected_genesis_block_id: str | None = None,
        genesis_block_path: str = GENESIS_BLOCK_PATH,
    ) -> None:
        if not isinstance(transport, TronHttpTransport):
            raise SettlementVerificationError("invalid_transport", "transport must implement TronHttpTransport")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 300:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 300]")
        self._transport = transport
        self._token_hex = tron_address_hex(token_contract, "token_contract")
        self._token_display = token_contract
        self._timeout = float(timeout_s)
        if not isinstance(allow_unsolidified, bool):
            raise SettlementVerificationError("invalid_config", "allow_unsolidified must be a bool")
        for name, path in (
            ("tx_info_path", tx_info_path),
            ("now_block_path", now_block_path),
            ("genesis_block_path", genesis_block_path),
        ):
            if not isinstance(path, str) or not _PATH_RE.fullmatch(path):
                raise SettlementVerificationError("invalid_path", f"{name} must be a plain API path")
            if not allow_unsolidified and not path.startswith(SOLIDITY_PATH_PREFIX):
                raise SettlementVerificationError(
                    "unsolidified_path", f"{name} must start with {SOLIDITY_PATH_PREFIX} unless allow_unsolidified=True"
                )
        if expected_genesis_block_id is not None and (
            not isinstance(expected_genesis_block_id, str) or not _TXID_RE.fullmatch(expected_genesis_block_id)
        ):
            raise SettlementVerificationError("invalid_genesis_block_id", "expected_genesis_block_id must be 64 hex")
        self._expected_genesis = None if expected_genesis_block_id is None else expected_genesis_block_id.lower()
        self._genesis_verified = False
        self._genesis_block_path = genesis_block_path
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

    async def _ensure_genesis(self) -> None:
        """When ``expected_genesis_block_id`` is set, check block 0 once; only a match is cached."""
        if self._expected_genesis is None or self._genesis_verified:
            return
        reply = await self._post(self._genesis_block_path, {"num": 0})
        block_id = reply.get("blockID") if isinstance(reply, dict) else None
        if not isinstance(block_id, str) or not _TXID_RE.fullmatch(block_id):
            raise SettlementVerificationError("genesis_mismatch", "the Tron API returned no genesis block id")
        if block_id.lower() != self._expected_genesis:
            raise SettlementVerificationError("genesis_mismatch", "the Tron API serves another network")
        self._genesis_verified = True

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        return await asyncio.wait_for(self._transport.post(path, body), timeout=self._timeout)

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
            sender_hex = None if expected_sender is None else tron_address_hex(expected_sender, "expected_sender")
            floor_block = None if min_block_number is None else strict_int(min_block_number, "min_block_number")
        except SettlementVerificationError as exc:
            return fail(exc.code)

        try:
            await self._ensure_genesis()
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
            if floor_block is not None and block < floor_block:
                return fail("block_before_minimum")
            now_block = _now_block_number(await self._post(self._now_block_path, {}))
            if now_block < block:
                return fail("block_ahead_of_head")
            confirmations = now_block - block + 1
            amount, matches = sum_tron_transfer_logs(
                info.get("log"), token_hex=self._token_hex, recipient_hex=recipient_hex, sender_hex=sender_hex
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
