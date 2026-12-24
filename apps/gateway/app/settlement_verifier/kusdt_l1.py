"""Testnet 10 kUSDT (KCC-20) direct Kaspa L1 covenant-output settlement verifier.

Verifies KCC-20 kUSDT transfers purely from Kaspa Testnet 10 Layer 1 transaction data with zero
third-party token indexer dependency:

1. Strictly Testnet 10 only (kaspa:testnet-10). Mainnet and any non-TN10 network or covenant ID fail closed.
2. Confirms transaction acceptance and DAA finality depth (configurable via KUSDT_TN10_MIN_DAA_DEPTH,
   default 10; Trestly bridge finality is 300 DAA).
3. Parses every KCC-20 input redeem script (4,031 bytes), verifies the BLAKE3 template hash, enforces
   exactly one transfer leader input (0x79c71c23), and checks spent input P2SH/covenant binding when present.
4. Decodes next_states from the leader input, rebuilds each output P2SH locking script with BLAKE2b-256,
   and requires byte-for-byte agreement with the transaction outputs tagged with the TN10 kUSDT covenant_id
   and authorized by the leader input.
5. Matches merchant outputs strictly against the merchant kaspatest: address type (P2PK Schnorr 0x00 ->
   owner_scheme 0; P2SH 0x08 -> owner_scheme 3), rejects any non-zero borrowing or extension fields,
   allows non-empty transaction payloads and varying KAS sompi amounts, and accepts exact or overpaid sums.
6. Optionally verifies the matched output UTXO is still unspent with matching covenantId via wRPC.

Read-only and fail closed throughout; nothing here signs, broadcasts, or moves funds.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

import httpx

from app.pay_addresses import (
    _KASPA_CHARSET,
    _KASPA_CHARSET_INDEX,
    _KASPA_CHECKSUM_CHARS,
    _convert_5_to_8,
    _kaspa_polymod,
)
from app.settlement_verifier._common import (
    KASPA_TESTNET_10,
    MAX_UINT64,
    KaspaNetwork,
    SettlementVerificationError,
    capped_http_json,
    resolve_kaspa_network,
    strict_int,
    u64_from_reply,
    validate_endpoint_url,
    validate_kaspa_address,
)
from app.settlement_verifier.kcc20 import (
    KUSDT_TEMPLATE_HASH,
    OWNER_SCHEME_P2PK_SCHNORR,
    OWNER_SCHEME_P2SH,
    ZERO_BYTES32,
    Kcc20ParseError,
    Kcc20State,
    ParsedKcc20Input,
    kcc20_output_script_public_key,
    parse_kcc20_signature_script,
)

KUSDT_RAIL: Final = "kusdt:kaspa"
KUSDT_DECIMALS: Final = 6
TN10_KUSDT_COVENANT_ID: Final = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb"
MAINNET_KUSDT_COVENANT_ID: Final = "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3"
DEFAULT_KUSDT_TN10_MIN_DAA_DEPTH: Final = 10
TRESTLY_TN10_FINALITY_DAA: Final = 300
KUSDT_TN10_MIN_DAA_DEPTH_ENV: Final = "KUSDT_TN10_MIN_DAA_DEPTH"
TN10_REST_API_BASE: Final = "https://api-tn10.kaspa.org"
TN10_REST_NETWORK_NAME: Final = "kaspa-testnet-10"

_TXID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_HASH_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX_EVEN_RE: Final = re.compile(r"^(?:[0-9a-fA-F]{2})*$")
_SCRIPT_RE: Final = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


def configured_kusdt_min_daa_depth(default: int = DEFAULT_KUSDT_TN10_MIN_DAA_DEPTH) -> int:
    """Read KUSDT_TN10_MIN_DAA_DEPTH from the environment, falling back to default (10)."""
    raw = os.environ.get(KUSDT_TN10_MIN_DAA_DEPTH_ENV)
    if raw is None or not raw.strip():
        return strict_int(default, "min_daa_depth", minimum=0, maximum=1_000_000)
    text = raw.strip()
    if not text.isdigit():
        raise SettlementVerificationError(
            "invalid_min_daa_depth", "KUSDT_TN10_MIN_DAA_DEPTH must be a non-negative integer"
        )
    return strict_int(int(text), "min_daa_depth", minimum=0, maximum=1_000_000)


_P2SH_SPK_RE: Final = re.compile(r"^aa20([0-9a-f]{64})87$")


def _convert_8_to_5(data: bytes) -> list[int]:
    accumulator = 0
    bits = 0
    out: list[int] = []
    for byte in data:
        accumulator = (accumulator << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            out.append((accumulator >> bits) & 0x1F)
    if bits:
        out.append((accumulator << (5 - bits)) & 0x1F)
    return out


def p2sh_address_from_script_public_key(script_public_key: object) -> str | None:
    """Derive the canonical ``kaspatest:`` P2SH address (version ``0x08``) from ``aa20 || hash32 || 87``.

    Returns ``None`` when ``script_public_key`` is not a 35-byte Kaspa P2SH locking script. The result never depends
    on any indexer supplied address field.
    """
    if not isinstance(script_public_key, str):
        return None
    match = _P2SH_SPK_RE.fullmatch(script_public_key.lower())
    if match is None:
        return None
    prefix = KASPA_TESTNET_10.address_prefix
    five_bit = _convert_8_to_5(b"\x08" + bytes.fromhex(match.group(1)))
    polymod = _kaspa_polymod([ord(char) & 0x1F for char in prefix] + [0] + five_bit + [0] * 8)
    checksum = [(polymod >> (5 * (7 - i))) & 0x1F for i in range(8)]
    return prefix + ":" + "".join(_KASPA_CHARSET[value] for value in five_bit + checksum)


def decode_kaspa_merchant_owner(
    address: object,
    *,
    network: KaspaNetwork = KASPA_TESTNET_10,
) -> tuple[str, int, bytes]:
    """Validate a kaspatest: merchant address and map it strictly to (canonical_address, owner_scheme, owner_32b).

    * Version 0x00 (P2PK Schnorr, 32-byte x-only pubkey) -> owner_scheme 0
    * Version 0x08 (P2SH, 32-byte script hash)           -> owner_scheme 3
    * Any other version (including ECDSA 0x01) or non-TN10 network fails closed.
    """
    if network != KASPA_TESTNET_10:
        raise SettlementVerificationError(
            "unsupported_network", "kUSDT L1 verification is enabled on kaspa:testnet-10 only"
        )
    canonical = validate_kaspa_address(address, network, "merchant_address")
    _, _, body = canonical.partition(":")
    values = [_KASPA_CHARSET_INDEX[char] for char in body]
    payload = _convert_5_to_8(values[:-_KASPA_CHECKSUM_CHARS])
    if not payload:
        raise SettlementVerificationError("invalid_merchant_address", "merchant_address payload is malformed")
    version = payload[0]
    owner_bytes = bytes(payload[1:])
    if version == 0x00 and len(owner_bytes) == 32:
        return canonical, OWNER_SCHEME_P2PK_SCHNORR, owner_bytes
    if version == 0x08 and len(owner_bytes) == 32:
        return canonical, OWNER_SCHEME_P2SH, owner_bytes
    raise SettlementVerificationError(
        "unsupported_merchant_address_type",
        "merchant_address must be a 32-byte P2PK Schnorr (0x00) or P2SH (0x08) address",
    )


# ---------------------------------------------------------------------------------------------- Transaction Records


@dataclass(frozen=True, slots=True)
class KusdtTxInput:
    """One Kaspa transaction input with its signature_script and optional previous outpoint metadata."""

    index: int
    signature_script: str
    previous_outpoint_hash: str | None = None
    previous_outpoint_index: int | None = None
    previous_outpoint_script_public_key: str | None = None
    previous_outpoint_covenant_id: str | None = None


@dataclass(frozen=True, slots=True)
class KusdtTxOutput:
    """One Kaspa transaction output including covenant_id and covenant_authorizing_input."""

    index: int
    amount_sompi: int
    script_public_key: str
    address: str
    covenant_id: str | None = None
    covenant_authorizing_input: int | None = None


@dataclass(frozen=True, slots=True)
class KusdtTxRecord:
    """One full Kaspa transaction record required for pure L1 KCC-20 verification."""

    txid: str
    inputs: tuple[KusdtTxInput, ...]
    outputs: tuple[KusdtTxOutput, ...]
    is_accepted: bool
    accepting_block_hash: str | None = None
    accepting_block_daa_score: int | None = None
    payload: str | None = None


@runtime_checkable
class KusdtTxLookup(Protocol):
    """Read-only transaction and DAA lookup for Testnet 10 kUSDT L1 verification."""

    @property
    def network_id(self) -> str: ...

    async def get_transaction(self, txid: str) -> KusdtTxRecord | None: ...

    async def current_daa_score(self) -> int: ...


@runtime_checkable
class KusdtUtxoChecker(Protocol):
    """Optional unspent UTXO check (for example via wRPC get_utxos_by_addresses)."""

    async def is_covenant_utxo_unspent(
        self,
        *,
        address: str,
        txid: str,
        output_index: int,
        expected_covenant_id: str,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class KusdtTransferProof:
    """Result of verifying a Testnet 10 kUSDT KCC-20 settlement transaction."""

    verified: bool
    txid: str
    network: str
    covenant_id: str
    merchant_address: str
    expected_amount_units: int
    matched_amount_units: int = 0
    decimals: int = KUSDT_DECIMALS
    output_index: int | None = None
    matched_output_indices: tuple[int, ...] = ()
    accepting_block_hash: str | None = None
    accepting_block_daa_score: int | None = None
    current_daa_score: int | None = None
    daa_depth: int | None = None
    utxo_unspent_checked: bool = False
    failure_reason: str | None = None
    detail: str | None = None

    def to_receipt_settlement_block(self) -> dict[str, Any] | None:
        """Return the canonical v2 receipt kusdt_settlement payload when verified."""
        if not self.verified or self.output_index is None:
            return None
        return {
            "covenant_id": self.covenant_id,
            "amount_units": self.matched_amount_units,
            "decimals": self.decimals,
            "output_index": self.output_index,
            "txid": self.txid,
            "network": self.network,
        }


# ---------------------------------------------------------------------------------------------- REST & wRPC Adapters


def _reply_u32(value: object, field: str) -> int:
    if isinstance(value, str) and value.isdigit() and len(value) <= 10:
        value = int(value)
    return strict_int(value, field, minimum=0, maximum=0xFFFFFFFF)


def parse_rest_kusdt_tx(
    body: dict[str, Any],
    *,
    expected_txid: str,
    accepting_block_daa_score: int | None = None,
) -> KusdtTxRecord:
    """Parse a Kaspa REST /transactions/{txid}?inputs=true&outputs=true JSON object into KusdtTxRecord."""
    reported = body.get("transaction_id")
    if not isinstance(reported, str) or reported.lower() != expected_txid:
        raise SettlementVerificationError("txid_mismatch", "Kaspa indexer returned another transaction")
    raw_inputs = body.get("inputs")
    if not isinstance(raw_inputs, list):
        raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction has no inputs")
    raw_outputs = body.get("outputs")
    if not isinstance(raw_outputs, list):
        raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction has no outputs")
    inputs: list[KusdtTxInput] = []
    for position, raw_in in enumerate(raw_inputs):
        if not isinstance(raw_in, dict):
            raise SettlementVerificationError("malformed_reply", "a Kaspa indexer input is not an object")
        in_index = _reply_u32(raw_in.get("index", position), "input_index")
        sig = raw_in.get("signature_script")
        if not isinstance(sig, str) or not _HEX_EVEN_RE.fullmatch(sig):
            raise SettlementVerificationError("malformed_reply", "a Kaspa indexer input signature_script is malformed")
        prev_hash = raw_in.get("previous_outpoint_hash")
        prev_hash_norm = prev_hash.lower() if isinstance(prev_hash, str) and _HASH_RE.fullmatch(prev_hash) else None
        prev_idx_raw = raw_in.get("previous_outpoint_index")
        prev_idx = _reply_u32(prev_idx_raw, "previous_outpoint_index") if prev_idx_raw is not None else None
        prev_spk = raw_in.get("previous_outpoint_script_public_key")
        prev_spk_norm = prev_spk.lower() if isinstance(prev_spk, str) and _SCRIPT_RE.fullmatch(prev_spk) else None
        prev_cov = raw_in.get("previous_outpoint_covenant_id")
        prev_cov_norm = prev_cov.lower() if isinstance(prev_cov, str) and _HASH_RE.fullmatch(prev_cov) else None
        inputs.append(
            KusdtTxInput(
                index=in_index,
                signature_script=sig.lower(),
                previous_outpoint_hash=prev_hash_norm,
                previous_outpoint_index=prev_idx,
                previous_outpoint_script_public_key=prev_spk_norm,
                previous_outpoint_covenant_id=prev_cov_norm,
            )
        )
    if len({inp.index for inp in inputs}) != len(inputs):
        raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction repeats an input index")
    outputs: list[KusdtTxOutput] = []
    for position, raw_out in enumerate(raw_outputs):
        if not isinstance(raw_out, dict):
            raise SettlementVerificationError("malformed_reply", "a Kaspa indexer output is not an object")
        out_index = _reply_u32(raw_out.get("index", position), "output_index")
        amount = u64_from_reply(raw_out.get("amount"), "amount")
        script = raw_out.get("script_public_key")
        if not isinstance(script, str) or not _SCRIPT_RE.fullmatch(script):
            raise SettlementVerificationError("malformed_reply", "a Kaspa indexer output script is malformed")
        address = raw_out.get("script_public_key_address")
        if not isinstance(address, str):
            address = ""
        cov_raw = raw_out.get("covenant_id")
        cov_id: str | None = None
        if cov_raw is not None:
            if not isinstance(cov_raw, str) or not _HASH_RE.fullmatch(cov_raw):
                raise SettlementVerificationError("malformed_reply", "a Kaspa indexer output covenant_id is malformed")
            cov_id = cov_raw.lower()
        auth_raw = raw_out.get("covenant_authorizing_input")
        auth_in: int | None = None
        if auth_raw is not None:
            auth_in = _reply_u32(auth_raw, "covenant_authorizing_input")
        outputs.append(
            KusdtTxOutput(
                index=out_index,
                amount_sompi=amount,
                script_public_key=script.lower(),
                address=address,
                covenant_id=cov_id,
                covenant_authorizing_input=auth_in,
            )
        )
    if len({out.index for out in outputs}) != len(outputs):
        raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction repeats an output index")
    is_accepted = body.get("is_accepted") is True
    block_hash = body.get("accepting_block_hash")
    accepting = block_hash.lower() if isinstance(block_hash, str) and _HASH_RE.fullmatch(block_hash) else None
    daa_score = accepting_block_daa_score
    if daa_score is None and body.get("accepting_block_daa_score") is not None:
        daa_score = u64_from_reply(body.get("accepting_block_daa_score"), "accepting_block_daa_score")
    payload = body.get("payload")
    payload_str = payload if isinstance(payload, str) else None
    return KusdtTxRecord(
        txid=expected_txid,
        inputs=tuple(inputs),
        outputs=tuple(outputs),
        is_accepted=is_accepted,
        accepting_block_hash=accepting,
        accepting_block_daa_score=daa_score,
        payload=payload_str,
    )


class RestKusdtTxLookup:
    """Public Kaspa Testnet 10 REST API lookup (inputs=true&outputs=true + block header DAA)."""

    def __init__(
        self,
        *,
        network: object = KASPA_TESTNET_10.network_id,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        resolved = resolve_kaspa_network(network)
        if resolved != KASPA_TESTNET_10:
            raise SettlementVerificationError("unsupported_network", "RestKusdtTxLookup supports kaspa:testnet-10 only")
        self._network = resolved
        self._base_url = validate_endpoint_url(base_url or TN10_REST_API_BASE, allow_query=False).rstrip("/")
        self._client = client
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 120:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 120]")
        self._timeout = float(timeout_s)
        self._network_checked = False

    @property
    def network_id(self) -> str:
        return self._network.network_id

    async def _get(self, path: str, params: dict[str, str] | None = None) -> tuple[int, Any]:
        return await capped_http_json(
            "GET",
            f"{self._base_url}{path}",
            client=self._client,
            timeout_s=self._timeout,
            label="Kaspa TN10 indexer",
            unavailable_code="lookup_unavailable",
            params=params,
            allow_404=True,
        )

    async def _blockdag(self) -> dict[str, Any]:
        status, body = await self._get("/info/blockdag")
        if status != 200 or not isinstance(body, dict):
            raise SettlementVerificationError("malformed_reply", "Kaspa TN10 indexer returned no blockdag info")
        if body.get("networkName") != TN10_REST_NETWORK_NAME:
            raise SettlementVerificationError("network_mismatch", "Kaspa indexer does not serve kaspa-testnet-10")
        self._network_checked = True
        return body

    async def get_transaction(self, txid: str) -> KusdtTxRecord | None:
        if not _TXID_RE.fullmatch(txid):
            raise SettlementVerificationError("invalid_txid", "txid must be 64 lowercase hex characters")
        if not self._network_checked:
            await self._blockdag()
        status, body = await self._get(
            f"/transactions/{txid}",
            {"inputs": "true", "outputs": "true", "resolve_previous_outpoints": "no"},
        )
        if status == 404:
            return None
        if not isinstance(body, dict):
            raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction is not an object")
        is_accepted = body.get("is_accepted") is True
        block_hash = body.get("accepting_block_hash")
        accepting = block_hash.lower() if isinstance(block_hash, str) and _HASH_RE.fullmatch(block_hash) else None
        daa_score: int | None = None
        if is_accepted and accepting is not None:
            b_status, block = await self._get(f"/blocks/{accepting}", {"includeTransactions": "false"})
            if b_status != 200 or not isinstance(block, dict) or not isinstance(block.get("header"), dict):
                raise SettlementVerificationError("malformed_reply", "Kaspa indexer has no accepting block header")
            verbose = block.get("verboseData")
            if isinstance(verbose, dict) and verbose.get("hash") not in (None, accepting):
                raise SettlementVerificationError("malformed_reply", "Kaspa indexer returned another block")
            daa_score = u64_from_reply(block["header"].get("daaScore"), "daaScore")
        return parse_rest_kusdt_tx(body, expected_txid=txid, accepting_block_daa_score=daa_score)

    async def current_daa_score(self) -> int:
        dag = await self._blockdag()
        return u64_from_reply(dag.get("virtualDaaScore"), "virtualDaaScore")


@runtime_checkable
class _WrpcClientLike(Protocol):
    async def get_utxos_by_addresses(self, request: dict[str, Any]) -> Any: ...


class WrpcKusdtUtxoChecker:
    """Optional Kaspa node wRPC unspent UTXO check verifying outpoint membership and covenantId."""

    def __init__(self, rpc_client: _WrpcClientLike) -> None:
        self._rpc = rpc_client

    async def is_covenant_utxo_unspent(
        self,
        *,
        address: str,
        txid: str,
        output_index: int,
        expected_covenant_id: str,
    ) -> bool:
        reply = await self._rpc.get_utxos_by_addresses({"addresses": [address]})
        entries = reply.get("entries", []) if isinstance(reply, dict) else reply
        if not isinstance(entries, list):
            return False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            outpoint = entry.get("outpoint")
            utxo_entry = entry.get("utxoEntry")
            if not isinstance(outpoint, dict) or not isinstance(utxo_entry, dict):
                continue
            entry_txid = outpoint.get("transactionId")
            entry_index = outpoint.get("index")
            entry_cov = utxo_entry.get("covenantId")
            if (
                isinstance(entry_txid, str)
                and entry_txid.lower() == txid
                and isinstance(entry_index, int)
                and not isinstance(entry_index, bool)
                and entry_index == output_index
                and isinstance(entry_cov, str)
                and entry_cov.lower() == expected_covenant_id
            ):
                return True
        return False


# ---------------------------------------------------------------------------------------------- Verifier


class KusdtL1Verifier:
    """Fail-closed Testnet 10 kUSDT (KCC-20) direct L1 settlement verifier."""

    def __init__(
        self,
        lookup: KusdtTxLookup,
        *,
        network: object = KASPA_TESTNET_10.network_id,
        covenant_id: str = TN10_KUSDT_COVENANT_ID,
        min_daa_depth: int | None = None,
        utxo_checker: KusdtUtxoChecker | None = None,
    ) -> None:
        self._lookup = lookup
        self._network_raw = network
        self._covenant_id = covenant_id.lower() if isinstance(covenant_id, str) else str(covenant_id)
        self._min_daa_depth = (
            configured_kusdt_min_daa_depth()
            if min_daa_depth is None
            else strict_int(min_daa_depth, "min_daa_depth", minimum=0, maximum=1_000_000)
        )
        self._utxo_checker = utxo_checker

    @property
    def min_daa_depth(self) -> int:
        return self._min_daa_depth

    async def verify(
        self,
        *,
        txid: object,
        merchant_address: object,
        expected_amount_units: object,
        min_daa_depth: int | None = None,
        network: object | None = None,
        covenant_id: str | None = None,
    ) -> KusdtTransferProof:
        """Verify one Testnet 10 kUSDT L1 settlement transaction; never raises on bad input or replies."""
        txid_str = txid if isinstance(txid, str) else str(txid)
        addr_str = merchant_address if isinstance(merchant_address, str) else str(merchant_address)
        amt_int = (
            expected_amount_units
            if isinstance(expected_amount_units, int) and not isinstance(expected_amount_units, bool)
            else 0
        )
        target_net_raw = self._network_raw if network is None else network
        if covenant_id is None:
            target_cov = self._covenant_id
        elif isinstance(covenant_id, str):
            target_cov = covenant_id.lower()
        else:
            target_cov = ""

        def fail(
            reason: str,
            detail: str,
            *,
            canonical_addr: str = addr_str,
            matched_amount: int = 0,
            output_indices: tuple[int, ...] = (),
            accepting_hash: str | None = None,
            accepting_daa: int | None = None,
            current_daa: int | None = None,
            daa_depth: int | None = None,
            utxo_checked: bool = False,
        ) -> KusdtTransferProof:
            return KusdtTransferProof(
                verified=False,
                txid=txid_str,
                network=str(target_net_raw),
                covenant_id=target_cov,
                merchant_address=canonical_addr,
                expected_amount_units=amt_int,
                matched_amount_units=matched_amount,
                decimals=KUSDT_DECIMALS,
                output_index=output_indices[0] if output_indices else None,
                matched_output_indices=output_indices,
                accepting_block_hash=accepting_hash,
                accepting_block_daa_score=accepting_daa,
                current_daa_score=current_daa,
                daa_depth=daa_depth,
                utxo_unspent_checked=utxo_checked,
                failure_reason=reason,
                detail=detail,
            )

        # 1. Strict Testnet 10 network gate
        try:
            resolved_net = resolve_kaspa_network(target_net_raw)
        except SettlementVerificationError as exc:
            return fail(exc.code, exc.message)
        if resolved_net != KASPA_TESTNET_10 or self._lookup.network_id != KASPA_TESTNET_10.network_id:
            return fail("unsupported_network", "kUSDT L1 verification is enabled on kaspa:testnet-10 only")

        # 2. Strict TN10 covenant_id gate (explicitly reject Mainnet covenant_id)
        if target_cov == MAINNET_KUSDT_COVENANT_ID:
            return fail("mainnet_covenant_rejected", "Mainnet kUSDT covenant_id is rejected on Testnet 10")
        if target_cov != TN10_KUSDT_COVENANT_ID:
            return fail("invalid_covenant_id", "covenant_id does not match Testnet 10 kUSDT")

        # 3. Validate txid, amount, depth, and merchant address
        if not isinstance(txid, str) or not _TXID_RE.fullmatch(txid):
            return fail("invalid_txid", "txid must be 64 lowercase hex characters")
        try:
            expected_units = strict_int(expected_amount_units, "expected_amount_units", minimum=1, maximum=MAX_UINT64)
            required_depth = (
                self._min_daa_depth
                if min_daa_depth is None
                else strict_int(min_daa_depth, "min_daa_depth", minimum=0, maximum=1_000_000)
            )
            canonical_merchant, expected_scheme, expected_owner = decode_kaspa_merchant_owner(
                merchant_address, network=KASPA_TESTNET_10
            )
        except SettlementVerificationError as exc:
            return fail(exc.code, exc.message)

        # 4. Fetch transaction
        try:
            tx = await self._lookup.get_transaction(txid)
        except SettlementVerificationError as exc:
            return fail(exc.code, exc.message, canonical_addr=canonical_merchant)
        except Exception as exc:
            return fail("lookup_unavailable", f"transaction lookup failed: {exc}", canonical_addr=canonical_merchant)
        if tx is None:
            return fail(
                "tx_not_found", "transaction was not found on Kaspa Testnet 10", canonical_addr=canonical_merchant
            )
        if tx.txid.lower() != txid:
            return fail(
                "txid_mismatch", "lookup returned a different transaction id", canonical_addr=canonical_merchant
            )

        # 4b. Structural uniqueness: every input / output index must be unique (custom lookups included)
        try:
            input_indices = [strict_int(inp.index, "input_index", minimum=0, maximum=0xFFFFFFFF) for inp in tx.inputs]
            output_indices = [
                strict_int(out.index, "output_index", minimum=0, maximum=0xFFFFFFFF) for out in tx.outputs
            ]
        except (SettlementVerificationError, TypeError, AttributeError):
            return fail(
                "malformed_tx_record", "transaction record has malformed indices", canonical_addr=canonical_merchant
            )
        if len(set(input_indices)) != len(input_indices):
            return fail(
                "duplicate_input_index",
                "transaction record repeats an input index",
                canonical_addr=canonical_merchant,
            )
        if len(set(output_indices)) != len(output_indices):
            return fail(
                "duplicate_output_index",
                "transaction record repeats an output index",
                canonical_addr=canonical_merchant,
            )

        # 5. Acceptance & DAA finality depth
        if not tx.is_accepted:
            return fail("tx_not_accepted", "transaction is not yet accepted", canonical_addr=canonical_merchant)
        if tx.accepting_block_hash is None or tx.accepting_block_daa_score is None:
            return fail(
                "missing_accepting_block",
                "accepted transaction is missing accepting block hash or DAA score",
                canonical_addr=canonical_merchant,
            )
        try:
            accepting_daa = strict_int(
                tx.accepting_block_daa_score, "accepting_block_daa_score", minimum=0, maximum=MAX_UINT64
            )
        except SettlementVerificationError:
            return fail(
                "malformed_daa_score",
                "accepting block DAA score is not a valid u64",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
            )
        try:
            current_daa = await self._lookup.current_daa_score()
        except SettlementVerificationError as exc:
            return fail(
                exc.code,
                exc.message,
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
            )
        except Exception as exc:
            return fail(
                "lookup_unavailable",
                f"current DAA score lookup failed: {exc}",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
            )
        try:
            current_daa = strict_int(current_daa, "current_daa_score", minimum=0, maximum=MAX_UINT64)
        except SettlementVerificationError:
            return fail(
                "malformed_daa_score",
                "current DAA score is not a valid u64",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
            )
        daa_depth = current_daa - accepting_daa
        if daa_depth < required_depth:
            return fail(
                "insufficient_daa_depth",
                f"DAA depth {daa_depth} is below required minimum {required_depth}",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )

        # 6. Identify covenant outputs & authorizing input indices
        cov_outputs = [out for out in tx.outputs if out.covenant_id == TN10_KUSDT_COVENANT_ID]
        if not cov_outputs:
            return fail(
                "no_kusdt_covenant_outputs",
                "transaction has no outputs carrying the Testnet 10 kUSDT covenant_id",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )
        auth_indices = {out.covenant_authorizing_input for out in cov_outputs}

        # 7. Parse all inputs & enforce exactly one KCC-20 transfer leader
        parsed_kcc20: list[tuple[KusdtTxInput, ParsedKcc20Input]] = []
        leaders: list[tuple[KusdtTxInput, ParsedKcc20Input]] = []
        for inp in tx.inputs:
            must_be_kcc20 = inp.index in auth_indices or inp.previous_outpoint_covenant_id == TN10_KUSDT_COVENANT_ID
            try:
                parsed = parse_kcc20_signature_script(
                    inp.signature_script,
                    expected_template_hash=KUSDT_TEMPLATE_HASH,
                    require_kcc20=must_be_kcc20,
                )
            except Kcc20ParseError as exc:
                return fail(
                    exc.code,
                    exc.message,
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            if parsed is None:
                continue
            if (
                inp.previous_outpoint_script_public_key is not None
                and inp.previous_outpoint_script_public_key.lower() != parsed.redeem_p2sh_script
            ):
                return fail(
                    "spent_input_p2sh_mismatch",
                    "spent KCC-20 input redeem script does not match previous outpoint script_public_key",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            if (
                inp.previous_outpoint_covenant_id is not None
                and inp.previous_outpoint_covenant_id.lower() != TN10_KUSDT_COVENANT_ID
            ):
                return fail(
                    "spent_input_covenant_mismatch",
                    "spent KCC-20 input previous outpoint covenant_id does not match TN10 kUSDT",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            parsed_kcc20.append((inp, parsed))
            if parsed.role == "leader":
                leaders.append((inp, parsed))
        if not leaders:
            return fail(
                "missing_leader_input",
                "transaction has no KCC-20 transfer leader input (0x79c71c23)",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )
        if len(leaders) > 1:
            return fail(
                "multiple_leader_inputs",
                "transaction has more than one KCC-20 transfer leader input",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )
        leader_input, leader_parsed = leaders[0]

        # 8. Verify covenant authorizing input, conservation, and output P2SH byte-for-byte
        for out in cov_outputs:
            if out.covenant_authorizing_input != leader_input.index:
                return fail(
                    "authorizing_input_mismatch",
                    "kUSDT output covenant_authorizing_input does not match leader input index",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
        next_states = leader_parsed.next_states
        if len(cov_outputs) != len(next_states):
            return fail(
                "next_states_output_count_mismatch",
                f"leader next_states count ({len(next_states)}) != kUSDT covenant outputs ({len(cov_outputs)})",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )
        spent_total = sum(parsed.spent_state.amount for _, parsed in parsed_kcc20)
        next_total = sum(state.amount for state in next_states)
        if next_total != spent_total:
            return fail(
                "amount_conservation_mismatch",
                f"sum(next_states)={next_total} does not equal sum(spent KCC-20 inputs)={spent_total}",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )
        verified_pairs: list[tuple[Kcc20State, KusdtTxOutput]] = []
        for state, out in zip(next_states, cov_outputs, strict=True):
            try:
                expected_spk = kcc20_output_script_public_key(state)
            except Kcc20ParseError as exc:
                return fail(
                    exc.code,
                    exc.message,
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            if out.script_public_key.lower() != expected_spk:
                return fail(
                    "output_p2sh_mismatch",
                    f"output {out.index} script_public_key does not match rebuilt KCC-20 P2SH script",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            verified_pairs.append((state, out))

        # 9. Match merchant outputs strictly by address scheme and enforce zero borrow/extension hooks
        matched_outputs: list[tuple[Kcc20State, KusdtTxOutput]] = []
        for state, out in verified_pairs:
            if state.owner != expected_owner:
                continue
            if state.owner_scheme != expected_scheme:
                return fail(
                    "owner_scheme_mismatch",
                    (
                        f"output {out.index} owner_scheme {state.owner_scheme} "
                        f"does not match merchant address scheme {expected_scheme}"
                    ),
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            if state.borrow_scheme != 0:
                return fail(
                    "nonzero_borrow_scheme",
                    f"output {out.index} has non-zero borrow_scheme ({state.borrow_scheme})",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            if state.borrow_guard != ZERO_BYTES32:
                return fail(
                    "nonzero_borrow_guard",
                    f"output {out.index} has non-zero borrow_guard",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            if state.extension_commitment != ZERO_BYTES32:
                return fail(
                    "nonzero_extension_commitment",
                    f"output {out.index} has non-zero extension_commitment",
                    canonical_addr=canonical_merchant,
                    accepting_hash=tx.accepting_block_hash,
                    accepting_daa=accepting_daa,
                    current_daa=current_daa,
                    daa_depth=daa_depth,
                )
            matched_outputs.append((state, out))
        if not matched_outputs:
            return fail(
                "no_matching_output",
                "transaction has no KCC-20 output paying the expected merchant address",
                canonical_addr=canonical_merchant,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )
        matched_amount = sum(state.amount for state, _ in matched_outputs)
        matched_indices = tuple(out.index for _, out in matched_outputs)
        if matched_amount < expected_units:
            return fail(
                "underpaid",
                f"matched kUSDT amount {matched_amount} is below expected {expected_units}",
                canonical_addr=canonical_merchant,
                matched_amount=matched_amount,
                output_indices=matched_indices,
                accepting_hash=tx.accepting_block_hash,
                accepting_daa=accepting_daa,
                current_daa=current_daa,
                daa_depth=daa_depth,
            )

        # 10. Optional wRPC unspent UTXO check
        utxo_checked = False
        if self._utxo_checker is not None:
            for _, out in matched_outputs:
                # Derive the P2SH address from the verified script_public_key; never trust REST out.address.
                derived_address = p2sh_address_from_script_public_key(out.script_public_key)
                if derived_address is None:
                    return fail(
                        "output_not_p2sh",
                        f"matched output {out.index} script_public_key is not a Kaspa P2SH script",
                        canonical_addr=canonical_merchant,
                        matched_amount=matched_amount,
                        output_indices=matched_indices,
                        accepting_hash=tx.accepting_block_hash,
                        accepting_daa=accepting_daa,
                        current_daa=current_daa,
                        daa_depth=daa_depth,
                    )
                try:
                    is_unspent = await self._utxo_checker.is_covenant_utxo_unspent(
                        address=derived_address,
                        txid=txid,
                        output_index=out.index,
                        expected_covenant_id=TN10_KUSDT_COVENANT_ID,
                    )
                except Exception as exc:
                    return fail(
                        "utxo_check_unavailable",
                        f"wRPC UTXO unspent check failed: {exc}",
                        canonical_addr=canonical_merchant,
                        matched_amount=matched_amount,
                        output_indices=matched_indices,
                        accepting_hash=tx.accepting_block_hash,
                        accepting_daa=accepting_daa,
                        current_daa=current_daa,
                        daa_depth=daa_depth,
                    )
                if not is_unspent:
                    return fail(
                        "utxo_not_unspent_or_wrong_covenant",
                        f"matched output {out.index} is not unspent with expected TN10 kUSDT covenantId",
                        canonical_addr=canonical_merchant,
                        matched_amount=matched_amount,
                        output_indices=matched_indices,
                        accepting_hash=tx.accepting_block_hash,
                        accepting_daa=accepting_daa,
                        current_daa=current_daa,
                        daa_depth=daa_depth,
                    )
            utxo_checked = True

        return KusdtTransferProof(
            verified=True,
            txid=txid,
            network=KASPA_TESTNET_10.network_id,
            covenant_id=TN10_KUSDT_COVENANT_ID,
            merchant_address=canonical_merchant,
            expected_amount_units=expected_units,
            matched_amount_units=matched_amount,
            decimals=KUSDT_DECIMALS,
            output_index=matched_indices[0],
            matched_output_indices=matched_indices,
            accepting_block_hash=tx.accepting_block_hash,
            accepting_block_daa_score=accepting_daa,
            current_daa_score=current_daa,
            daa_depth=daa_depth,
            utxo_unspent_checked=utxo_checked,
            failure_reason=None,
            detail=None,
        )
